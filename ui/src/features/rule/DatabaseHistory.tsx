import type { DatabaseHistoryRow, RuleView } from '../../api/types';
import { Revision, Timestamp } from '../../components/common';
import { Icon } from '../../components/Icon';
import { Pill } from '../../components/Status';
import { howMeta, tookLabel } from '../../lib/history';
import { useQuery } from '../../lib/useQuery';

/** Whether the rule is given a database's structure: only then does its database keep a history of steps. */
export function keepsDatabaseHistory(rule: RuleView): boolean {
  return rule.updateStrategy === 'STRATEGY_SCHEMA';
}

/**
 * "In the database": the rows of the environment's history table, newest first, each with how it came to be: ran, found
 * already done, adopted with the database, or made from a definition. Reads the database when it opens.
 */
export function DatabaseHistory({ rule, env }: { rule: RuleView; env: string }) {
  const found = useQuery(`database-history:${rule.tenant}:${rule.name}:${env}`, api => api.databaseHistory(rule.name, env, rule.tenant), { poll: false });
  const data = found.data;
  return (
    <section className="stack" aria-label="In the database">
      <div className="row" style={{ gap: 8, justifyContent: 'space-between' }}>
        <h4 style={{ margin: 0 }}>In the database</h4>
        <button type="button" className="btn btn--ghost btn--sm" onClick={found.reload} aria-label="Refresh the database's history">
          <Icon name="refresh" size={13} /> Refresh
        </button>
      </div>
      {found.error && !data ? (
        <p className="secondary" role="alert">Could not read the database&apos;s history: {String((found.error as Error).message ?? found.error)}</p>
      ) : !data ? (
        <p className="secondary">Reading the database…</p>
      ) : data.error ? (
        <p className="secondary" role="alert">{data.error}</p>
      ) : !data.supported ? null : data.rows.length === 0 ? (
        <p className="secondary">The database holds no history yet: nothing has been run in it.</p>
      ) : (
        <>
          <div className="table-wrap">
            <table className="table table--compact">
              <thead>
                <tr>
                  <th>How</th>
                  <th>What</th>
                  <th>Commit</th>
                  <th>When</th>
                  <th>Took</th>
                  <th>{data.rows[0].kind === 'data migration' ? 'Matched · changed' : 'File'}</th>
                </tr>
              </thead>
              <tbody>
                {data.rows.map(row => <HistoryRow key={row.id} row={row} />)}
              </tbody>
            </table>
          </div>
          {data.total > data.rows.length && <p className="secondary">The newest {data.rows.length} of {data.total} are listed.</p>}
          {data.shape && (
            <p className="secondary">
              Shape recorded <Timestamp iso={data.shape.appliedAt} />, commit <span className="mono" title={data.shape.commit}>{data.shape.commit.slice(0, 8)}</span>.
            </p>
          )}
        </>
      )}
    </section>
  );
}

function HistoryRow({ row }: { row: DatabaseHistoryRow }) {
  const how = howMeta(row.how);
  return (
    <tr>
      <td><Pill tone={how.tone} label={how.label} description={how.description} /></td>
      <td><span className="mono" title={row.sha256 ? `sha256 ${row.sha256}` : undefined}>{row.label}</span></td>
      <td><Revision sha={row.commit} /></td>
      <td><Timestamp iso={row.appliedAt} /></td>
      <td className="num">{tookLabel(row.tookMs) || <span className="muted">—</span>}</td>
      <td>
        {row.kind === 'data migration'
          ? <span className="num">{row.matched ?? '—'} · {row.modified ?? '—'}</span>
          : <span className="mono">{row.file}</span>}
      </td>
    </tr>
  );
}
