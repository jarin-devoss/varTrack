import { useState } from 'react';
import type { DefinitionChange as Change, RuleView } from '../../api/types';
import { Segmented } from '../../components/common';
import { changed, compact, diffLines, type DiffLine, type Skipped } from '../../lib/linediff';
import { useQuery } from '../../lib/useQuery';

type Shown = 'change' | 'git';

/** What to do about a definition changed by hand, in the words of the rule's own settings. */
export function whatToDo(selfHeal: boolean, env: string, state: Change['state']): string {
  if (state === 'same') return '';
  const how = state === 'dropped' ? 'makes it again' : 'puts it back';
  // A definition changed by hand is shown and not counted as drift, so the watcher starts no sync for it: it waits for the next one.
  return selfHeal
    ? `Self-heal ${how} from Git at the next sync of ${env} (a push, or Sync ${env}); the watcher does not start one for it.`
    : `Sync ${env} does not ${state === 'dropped' ? 'make it again' : 'put it back'} while self-heal is off: turn self_heal on in config.cue, or change the definition in Git.`;
}

/**
 * What a hand change did to a view or function: the database's text as varTrack made it against its text now, both in the
 * database's own wording, so that only the hand change shows. Git's text, which the database rewrites, is the other tab.
 */
export function DefinitionChange({ rule, env, definition }: { rule: RuleView; env: string; definition: string }) {
  const found = useQuery(`definition:${rule.tenant}:${rule.name}:${env}:${definition}`, api => api.definitionChange(rule.name, env, definition, rule.tenant), { poll: false });
  const [shown, setShown] = useState<Shown>('change');
  const [all, setAll] = useState(false);
  const data = found.data;
  if (found.error && !data) return <p className="secondary" role="alert">Could not read {definition}: {String((found.error as Error).message ?? found.error)}</p>;
  if (!data) return <p className="secondary">Reading {definition}…</p>;
  const todo = whatToDo(data.selfHeal, env, data.state);
  return (
    <div className="stack" aria-label={`The change to ${definition}`}>
      <Segmented
        label="Show"
        value={shown}
        onChange={setShown}
        options={[{ value: 'change', label: 'The change' }, { value: 'git', label: 'Git' }]}
      />
      {shown === 'git' ? (
        <Text text={data.git} caption="Git's text, as written. The database rewrites it when it makes it, so it is not what the change is compared with." />
      ) : data.state === 'same' ? (
        <p className="secondary">No difference now: {definition} reads as varTrack made it.</p>
      ) : (
        <ChangeLines data={data} all={all} onAll={setAll} />
      )}
      {data.truncated && <p className="secondary">A text is longer than 200,000 characters and is cut.</p>}
      {shown === 'change' && todo && <p className="secondary">{todo}</p>}
    </div>
  );
}

function ChangeLines({ data, all, onAll }: { data: Change; all: boolean; onAll: (all: boolean) => void }) {
  if (data.state === 'dropped') {
    return (
      <>
        <p className="secondary">Not in the database. It was this when varTrack made it:</p>
        <Lines lines={data.madeAs.split('\n').map(text => ({ op: 'del' as const, text }))} />
      </>
    );
  }
  const diff = diffLines(data.madeAs, data.now ?? '');
  if (!diff) {
    return (
      <>
        <p className="secondary">Too long, or too many changes, to show line by line: the text as varTrack made it, then now.</p>
        <Text text={data.madeAs} caption="As varTrack made it" />
        <Text text={data.now ?? ''} caption="Now" />
      </>
    );
  }
  if (!changed(diff)) return <p className="secondary">No difference now: only the spacing differs.</p>;
  return (
    <>
      <div className="row" style={{ gap: 8, justifyContent: 'space-between' }}>
        <span className="secondary">As varTrack made it, against now</span>
        <button type="button" className="btn btn--ghost btn--sm" onClick={() => onAll(!all)}>{all ? 'Show only the change' : 'Show all'}</button>
      </div>
      <Lines lines={all ? diff : compact(diff, 2)} />
    </>
  );
}

const SIGN = { same: ' ', add: '+', del: '−' } as const;

function Lines({ lines }: { lines: (DiffLine | Skipped)[] }) {
  return (
    <div className="diff">
      <div className="diff__body" role="table" aria-label="Lines changed">
        {lines.map((line, index) =>
          line.op === 'skip' ? (
            <div key={index} className="diff__line" role="row"><span className="diff__sign" /><span className="diff__text muted">… {line.count} unchanged line{line.count === 1 ? '' : 's'}</span></div>
          ) : (
            <div key={index} className={`diff__line${line.op === 'same' ? '' : ` diff__line--${line.op}`}`} role="row">
              <span className="diff__sign" aria-label={line.op === 'add' ? 'added' : line.op === 'del' ? 'removed' : undefined}>{SIGN[line.op]}</span>
              <span className="diff__text" role="cell">{line.text}</span>
            </div>
          ),
        )}
      </div>
    </div>
  );
}

function Text({ text, caption }: { text: string; caption: string }) {
  return (
    <>
      <p className="secondary">{caption}</p>
      <Lines lines={text.split('\n').map(t => ({ op: 'same' as const, text: t }))} />
    </>
  );
}
