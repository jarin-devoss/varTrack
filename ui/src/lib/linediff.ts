/** A line diff of two texts: what was removed from the first and added in the second. Small and in-house: the texts are a
 * view, a function or a schema file, a few hundred lines usually and a few thousand at most. */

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

/** Above this many lines on a side the diff is not made. */
export const MAX_DIFF_LINES = 20000;

/** Above this many lines removed and added together the diff is not made: a person cannot read it line by line, and the
 * work grows with the square of it. */
export const MAX_DIFF_CHANGES = 2000;

const lines = (text: string): string[] => {
  const found = text.split(/\r?\n/);
  if (found.length && found[found.length - 1] === '') found.pop();
  return found;
};

/**
 * The lines of *before* and *after* in order, each marked as kept, removed or added (a shortest edit script, Myers' O(ND)
 * algorithm: the time grows with the lines that differ, not with the lines in the texts). Trailing spaces do not make a
 * line different. Null when a side has more than MAX_DIFF_LINES lines, or the texts differ in more than MAX_DIFF_CHANGES.
 */
export function diffLines(before: string, after: string): DiffLine[] | null {
  const a = lines(before);
  const b = lines(after);
  if (a.length > MAX_DIFF_LINES || b.length > MAX_DIFF_LINES) return null;

  // Every distinct line, with its trailing spaces cut, is a number once; the rest compares numbers.
  const ids = new Map<string, number>();
  const idOf = (line: string): number => {
    const key = line.trimEnd();
    let id = ids.get(key);
    if (id === undefined) {
      id = ids.size;
      ids.set(key, id);
    }
    return id;
  };
  const x = Int32Array.from(a, idOf);
  const y = Int32Array.from(b, idOf);

  // What both texts begin and end with is kept as it is; only the lines between are searched.
  let head = 0;
  while (head < x.length && head < y.length && x[head] === y[head]) head++;
  let tail = 0;
  while (tail < x.length - head && tail < y.length - head && x[x.length - 1 - tail] === y[y.length - 1 - tail]) tail++;

  const middle = edits(x.subarray(head, x.length - tail), y.subarray(head, y.length - tail));
  if (!middle) return null;

  const out: DiffLine[] = [];
  for (let i = 0; i < head; i++) out.push({ op: 'same', text: b[i] });
  let i = head;
  let j = head;
  for (const op of middle) {
    if (op === 'same') out.push({ op, text: b[j++] }), i++;
    else if (op === 'del') out.push({ op, text: a[i++] });
    else out.push({ op, text: b[j++] });
  }
  for (let k = 0; k < tail; k++) out.push({ op: 'same', text: b[j++] });
  return out;
}

/** The shortest script that turns *a* into *b*, or null when it takes more than MAX_DIFF_CHANGES lines removed and added. */
function edits(a: Int32Array, b: Int32Array): DiffOp[] | null {
  const n = a.length;
  const m = b.length;
  if (n === 0 || m === 0) return [...Array<DiffOp>(n).fill('del'), ...Array<DiffOp>(m).fill('add')];
  const limit = Math.min(n + m, MAX_DIFF_CHANGES);
  const offset = limit + 1;
  // furthest[offset + k]: how far along a the best path on diagonal k (x - y = k) got.
  const furthest = new Int32Array(2 * limit + 3);
  const trace: Int32Array[] = [];
  let found = -1;
  for (let d = 0; d <= limit && found < 0; d++) {
    for (let k = -d; k <= d; k += 2) {
      let px = k === -d || (k !== d && furthest[offset + k - 1] < furthest[offset + k + 1]) ? furthest[offset + k + 1] : furthest[offset + k - 1] + 1;
      let py = px - k;
      while (px < n && py < m && a[px] === b[py]) {
        px++;
        py++;
      }
      furthest[offset + k] = px;
      if (px >= n && py >= m) found = d;
    }
    // What round d left on the diagonals -d..d, which the walk back from the end needs.
    if (found < 0) trace.push(furthest.slice(offset - d, offset + d + 1));
  }
  if (found < 0) return null;

  const script: DiffOp[] = [];
  let px = n;
  let py = m;
  for (let d = found; d > 0; d--) {
    const before = trace[d - 1];
    const at = (k: number) => before[k + d - 1];
    const k = px - py;
    const down = k === -d || (k !== d && at(k - 1) < at(k + 1));
    const fromK = down ? k + 1 : k - 1;
    const fromX = at(fromK);
    const fromY = fromX - fromK;
    const afterX = down ? fromX : fromX + 1;
    const afterY = down ? fromY + 1 : fromY;
    while (px > afterX && py > afterY) {
      script.push('same');
      px--;
      py--;
    }
    script.push(down ? 'add' : 'del');
    px = fromX;
    py = fromY;
  }
  while (px > 0 && py > 0) {
    script.push('same');
    px--;
    py--;
  }
  return script.reverse();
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
