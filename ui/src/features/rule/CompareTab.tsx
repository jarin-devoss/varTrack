import { useState } from 'react';
import type { EnvironmentDifference, RuleView } from '../../api/types';
import { EmptyState, ErrorState, LoadingRows, Notice } from '../../components/common';
import { Icon } from '../../components/Icon';
import { useQuery } from '../../lib/useQuery';
import { diffable } from '../../lib/status';

/** The sinks that keep objects two environments can be compared by: a database's migrations, tables and indexes. */
export const COMPARABLE_SINKS = ['sql', 'mongo'];

const SIDE: Record<EnvironmentDifference['state'], string> = { only_a: 'only here', only_b: 'only there', differs: 'differs' };

/** Two environments' databases side by side: what one holds that the other does not, in the drift report's words. */
export function CompareTab({ rule }: { rule: RuleView }) {
  const envs = rule.targets.filter(t => diffable(t).can).map(t => t.env);
  const [a, setA] = useState(envs[0] ?? '');
  const [b, setB] = useState(envs[1] ?? '');
  const ready = !!a && !!b && a !== b && envs.includes(a) && envs.includes(b);
  const found = useQuery(ready ? `compare:${rule.tenant}:${rule.name}:${a}:${b}` : null, api => api.compareEnvironments(rule.name, a, b, rule.tenant), { poll: false });

  return (
    <div className="stack">
      <div className="filter-form">
        <label className="row" style={{ gap: 6 }}>
          <span className="secondary">Compare</span>
          <select className="ffield" aria-label="Compare" value={a} onChange={e => setA(e.target.value)}>
            {envs.map(e => <option key={e} value={e}>{e}</option>)}
          </select>
        </label>
        <label className="row" style={{ gap: 6 }}>
          <span className="secondary">with</span>
          <select className="ffield" aria-label="With" value={b} onChange={e => setB(e.target.value)}>
            {envs.map(e => <option key={e} value={e}>{e}</option>)}
          </select>
        </label>
      </div>

      {!ready ? (
        <EmptyState compact icon="diff" title="Pick two environments">
          {envs.length < 2 ? 'Only one environment of this rule has been written, so there is nothing to compare it with.' : 'Choose two different environments.'}
        </EmptyState>
      ) : found.error && !found.data ? (
        <ErrorState error={found.error} what="the two databases" onRetry={found.reload} />
      ) : !found.data ? (
        <LoadingRows rows={4} height={30} />
      ) : found.data.same ? (
        <Notice tone="good" icon="check">
          {a} and {b} hold the same objects ({found.data.objects[0]} each), with the same sha256 and the same shape.
        </Notice>
      ) : (
        <>
          <p className="secondary">
            <strong className="num">{found.data.count}</strong> {found.data.count === 1 ? 'object differs' : 'objects differ'} between {a} ({found.data.objects[0]} objects) and {b} ({found.data.objects[1]}).
            {found.data.count > found.data.differences.length && ` The first ${found.data.differences.length} are listed.`}
          </p>
          <ul className="compare-list">
            {found.data.differences.map(d => (
              <li key={d.object} className="row" style={{ gap: 8 }}>
                <Icon name={d.state === 'differs' ? 'diff' : 'minusCircle'} size={13} />
                <span>{d.message}</span>
                <span className="secondary">{d.state === 'differs' ? SIDE.differs : d.state === 'only_a' ? `only in ${a}` : `only in ${b}`}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
