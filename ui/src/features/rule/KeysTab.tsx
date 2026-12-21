import { Fragment, useMemo, useState } from 'react';
import type { KeyEntry, KeyState, RuleView } from '../../api/types';
import { EmptyState, ErrorState, LoadingRows, Notice, Segmented } from '../../components/common';
import { Icon } from '../../components/Icon';
import { SearchBox } from '../../components/SearchBox';
import { StatusIcon } from '../../components/Status';
import { runRights } from '../../lib/rules';
import { diffable } from '../../lib/status';
import type { Tone } from '../../lib/status';
import { useQuery } from '../../lib/useQuery';
import { DefinitionChange } from './DefinitionChange';

export type KeyFilter = 'all' | 'changed' | 'secrets' | 'protected';

const STATE: Record<KeyState, { label: string; tone: Tone; icon: 'checkCircle' | 'alertTriangle' | 'minusCircle' | 'helpCircle' }> = {
  synced: { label: 'Matches Git', tone: 'good', icon: 'checkCircle' },
  drifted: { label: 'Changed in sink', tone: 'warning', icon: 'alertTriangle' },
  missing: { label: 'Missing from sink', tone: 'warning', icon: 'minusCircle' },
  unmanaged: { label: 'Not in Git', tone: 'serious', icon: 'helpCircle' },
  unreadable: { label: 'Write-only in sink', tone: 'neutral', icon: 'helpCircle' },
  ignored: { label: 'Not compared', tone: 'neutral', icon: 'minusCircle' },
};

const CHANGED: KeyState[] = ['drifted', 'missing', 'unmanaged'];

interface Props {
  rule: RuleView;
  /** The environment shown: one that can be compared (never a leftover, or one nothing has written). Absent when there is none. */
  env?: string;
  onEnvChange: (env: string) => void;
  filter: KeyFilter;
  onFilterChange: (f: KeyFilter) => void;
  onSync: (env: string, dryRun?: boolean) => void;
}

export function KeysTab({ rule, env, onEnvChange, filter, onFilterChange, onSync }: Props) {
  const keys = useQuery(env ? `keys:${rule.tenant}:${rule.name}:${env}` : null, api => api.listKeys(rule.name, env!, rule.tenant));
  const [search, setSearch] = useState('');
  const rights = runRights(rule);
  // Keys are read from the store and compared with Git: an environment nothing has written, or no branch feeds, has none to show.
  const comparable = rule.targets.filter(t => diffable(t).can);
  const target = rule.targets.find(t => t.env === env);

  const all = keys.data ?? [];
  const counts = {
    drifted: all.filter(k => k.state === 'drifted').length,
    missing: all.filter(k => k.state === 'missing').length,
    unmanaged: all.filter(k => k.state === 'unmanaged').length,
  };
  const changed = counts.drifted + counts.missing + counts.unmanaged;
  // Keys a file the rule no longer reads left in the sink are not drift: the environment reads Synced against the files the rule names now.
  const drift = counts.drifted + counts.missing;
  const leftBy = [...new Set(all.filter(k => k.state === 'unmanaged' && k.sourceFile).map(k => k.sourceFile))];

  const shown = useMemo(() => {
    const q = search.trim().toLowerCase();
    return all.filter(k => {
      if (filter === 'changed' && !CHANGED.includes(k.state)) return false;
      if (filter === 'secrets' && !k.secret) return false;
      if (filter === 'protected' && !k.protected) return false;
      if (!q) return true;
      return k.key.toLowerCase().includes(q) || (!k.secret && `${k.gitValue ?? ''} ${k.liveValue ?? ''}`.toLowerCase().includes(q));
    });
  }, [all, filter, search]);

  return (
    <div className="stack">
      <div className="filter-form">
        {comparable.length > 1 && (
          <Segmented label="Environment" value={env ?? ''} onChange={onEnvChange} options={comparable.map(t => ({ value: t.env, label: t.env }))} />
        )}
        <Segmented
          label="Show"
          value={filter}
          onChange={onFilterChange}
          options={[
            { value: 'all', label: 'All' },
            { value: 'changed', label: `Changed${changed ? ` (${changed})` : ''}` },
            { value: 'secrets', label: 'Secrets' },
            { value: 'protected', label: 'Protected' },
          ]}
        />
        <SearchBox value={search} onChange={setSearch} placeholder="Search keys and values…" />
      </div>

      {target && keys.data && (
        <p className="secondary">
          <strong className="num">{all.length - counts.unmanaged}</strong> keys from Git in <code>{target.destination}</code>
          {changed > 0 ? (
            <>
              {' '}· {[counts.drifted && `${counts.drifted} changed in the sink`, counts.missing && `${counts.missing} missing`, counts.unmanaged && `${counts.unmanaged} not in Git`].filter(Boolean).join(', ')}
            </>
          ) : (
            ' · everything matches Git'
          )}
        </p>
      )}

      {(drift > 0 || counts.unmanaged > 0) && target && (
        <Notice tone={drift > 0 ? 'warning' : 'info'}>
          <div className="row row--wrap" style={{ gap: 8 }}>
            <span style={{ flex: 1, minWidth: 240 }}>
              {drift > 0 &&
                (rule.selfHeal ? 'Self-heal restores changed and missing keys from Git.' : 'Self-heal is off for this rule — sync to restore Git values.')}{' '}
              {counts.unmanaged > 0 &&
                `${leftBy.length > 0 ? `${leftBy.join(', ')} is no longer read by the rule: its keys stay in the sink. ` : ''}${
                  rule.prune.enabled ? 'Keys not in Git are deleted when you sync with prune.' : 'Keys not in Git are kept because pruning is off.'
                }`}
            </span>
            <button className="btn btn--sm" onClick={() => onSync(env!)} disabled={!rights.sync} title={rights.reason}>
              <Icon name="refresh" size={14} /> Sync {env}
            </button>
            {!rights.sync && (
              <button className="btn btn--sm" onClick={() => onSync(env!, true)}>
                <Icon name="play" size={14} /> Dry run {env}
              </button>
            )}
          </div>
        </Notice>
      )}

      <div className="diff">
        {!env ? (
          <EmptyState compact icon="key" title="No keys to show yet">
            No environment of this rule has been written, so there are no keys in the store to compare with Git. Sync one first.
          </EmptyState>
        ) : keys.error && !keys.data ? (
          <ErrorState error={keys.error} what="key values" onRetry={keys.reload} />
        ) : !keys.data ? (
          <div className="card__body">
            <LoadingRows rows={6} height={30} />
          </div>
        ) : shown.length === 0 ? (
          <EmptyState compact icon={filter === 'changed' ? 'checkCircle' : 'search'} title={filter === 'changed' && !search ? 'No changed keys' : 'No keys match'}>
            {filter === 'changed' && !search ? 'The sink matches Git for this environment.' : 'Try another filter or search.'}
          </EmptyState>
        ) : (
          <KeyTable keys={shown} protection={rule.prune.protection} rule={rule} env={env} />
        )}
      </div>
    </div>
  );
}

function KeyTable({ keys, protection, rule, env }: { keys: KeyEntry[]; protection: string[]; rule: RuleView; env: string }) {
  const [open, setOpen] = useState<Set<string>>(new Set());
  const toggle = (key: string) => setOpen(was => { const now = new Set(was); if (!now.delete(key)) now.add(key); return now; });
  return (
    <div className="table-wrap">
      <table className="table table--compact">
        <thead>
          <tr>
            <th>Key</th>
            <th>Current · sink</th>
            <th>Desired · Git</th>
            <th>State</th>
          </tr>
        </thead>
        <tbody>
          {keys.map(k => {
            const s = STATE[k.state];
            const differs = CHANGED.includes(k.state);
            const definition = k.detail === 'definition';
            return (
              <Fragment key={k.key}>
              <tr className={k.state === 'drifted' ? 'row--drifted' : undefined}>
                <td>
                  <span className="row" style={{ gap: 6 }}>
                    <span className="mono">{k.key}</span>
                    {k.secret && <Icon name="lock" size={13} className="muted" label="Secret — value resolved from the secret manager" />}
                    {k.protected && (
                      <Icon name="shield" size={13} className="muted" label={`Protected from prune (${protection.join(', ')})`} />
                    )}
                  </span>
                </td>
                <td>
                  <Value value={k.liveValue} absent="not in sink" changed={differs && k.liveValue !== undefined} side="live" />
                </td>
                <td>
                  <Value value={k.gitValue} absent="not in Git" changed={differs && k.gitValue !== undefined} side="git" />
                </td>
                <td style={{ whiteSpace: 'nowrap' }}>
                  <span className="badge">
                    <StatusIcon icon={s.icon} tone={s.tone} size={14} />
                    {s.label}
                  </span>
                  {k.reason && (
                    <div className="muted" style={{ fontSize: 12, whiteSpace: 'normal' }}>
                      {k.reason}
                      {k.sourceFile ? ` (${k.sourceFile})` : ''}
                    </div>
                  )}
                  {definition && (
                    <button type="button" className="btn btn--ghost btn--sm" aria-expanded={open.has(k.key)} onClick={() => toggle(k.key)}>
                      {open.has(k.key) ? 'Hide the change' : 'Show the change'}
                    </button>
                  )}
                </td>
              </tr>
              {definition && open.has(k.key) && (
                <tr>
                  <td colSpan={4}>
                    <DefinitionChange rule={rule} env={env} definition={k.key} />
                  </td>
                </tr>
              )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Value({ value, absent, changed, side }: { value?: string; absent: string; changed: boolean; side: 'git' | 'live' }) {
  if (value === undefined) return <span className="value value--absent">{absent}</span>;
  const cls = changed ? (side === 'git' ? ' value--git-changed' : ' value--live-changed') : '';
  return <span className={`value${cls}`}>{value}</span>;
}
