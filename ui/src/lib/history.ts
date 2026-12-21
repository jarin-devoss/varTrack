import type { Tone } from './status';

/** How a step of a database's history came to be, in words: what the history table calls ran, found, adopted and defined. */
interface HowMeta {
  label: string;
  tone: Tone;
  description: string;
}

const HOW: Record<string, HowMeta> = {
  ran: { label: 'Ran', tone: 'neutral', description: 'varTrack ran it, and recorded it so that it never runs again.' },
  found: { label: 'Found done', tone: 'progress', description: 'It was already done in the database when varTrack came to run it, so varTrack recorded it and did not run it.' },
  adopted: { label: 'Adopted', tone: 'progress', description: 'The database was built before varTrack, and this step was recorded when the rule took it over. It did not run.' },
  defined: { label: 'Made', tone: 'neutral', description: 'A view or function varTrack made from Git, and made again when Git changed it.' },
  started: { label: 'Started', tone: 'warning', description: 'It started and was never recorded as finished: check the data, then set its state to applied.' },
};

export function howMeta(how: string): HowMeta {
  return HOW[how] ?? { label: how || 'Unknown', tone: 'neutral', description: `The history table says: ${how}.` };
}

/** How long a step took: `1.2 s`, `340 ms`; empty for a step that ran nothing (found, adopted, made). */
export function tookLabel(ms: number): string {
  if (!ms || ms < 0) return '';
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60_000)} min ${Math.round((ms % 60_000) / 1000)} s`;
}

/** A commit as the first 8 characters of its sha. */
export function shortCommit(sha: string): string {
  return sha ? sha.slice(0, 8) : '';
}
