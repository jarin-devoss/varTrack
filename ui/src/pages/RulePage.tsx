import { useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { useApi } from '../api';
import { isNotAvailable } from '../api/http';
import type { RuleList, RuleView } from '../api/types';
import { EmptyState, ErrorState, LoadingRows, Notice, Segmented, Timestamp } from '../components/common';
import { Hero, type HeroColor } from '../components/Hero';
import { Icon, SINK_LABEL } from '../components/Icon';
import { Panel, UTabs } from '../components/Panel';
import { Star } from '../components/Row';
import { DriftPill, driftIcon, OpPill, SyncPill } from '../components/Status';
import { asGroups, EventRow } from '../features/events';
import { ruleHref, taskHref } from '../features/links';
import { CompareTab, COMPARABLE_SINKS } from '../features/rule/CompareTab';
import { DefinitionTab } from '../features/rule/DefinitionTab';
import { HistoryTimeline } from '../features/rule/HistoryTimeline';
import { KeysTab, type KeyFilter } from '../features/rule/KeysTab';
import { NoFallback, ResolutionSteps } from '../features/rule/resolution';
import { fileSummary, repoSummary, ruleColor } from '../features/ruleViews';
import { EnvBox, EnvPanel, ENV_VIEWS, type EnvView } from '../features/state';
import { RunLogPanel } from '../features/RunLogPanel';
import { SyncPanel } from '../features/SyncPanel';
import { usePageTitle } from '../layout/page';
import { usePinned } from '../lib/prefs';
import { isPinned, runRights } from '../lib/rules';
import { useRules } from '../lib/useRules';
import { DRIFT_SEVERITY, diffable, ruleDrift, ruleSync, TRIGGER, targetSync, type SyncStatus } from '../lib/status';
import { writtenSentence } from '../lib/outcome';
import { peekQuery, useQuery } from '../lib/useQuery';
import { useToast } from '../components/Toasts';

type RuleTab = 'overview' | 'history' | 'events' | 'definition';
type EnvTab = 'environments' | 'keys' | 'compare';
const ENV_TABS: EnvTab[] = ['environments', 'keys', 'compare'];
const KEY_FILTERS: KeyFilter[] = ['all', 'changed', 'secrets', 'protected'];
const SYNC_RANK: Record<SyncStatus, number> = { OutOfSync: 0, Unknown: 1, Synced: 2 };

export function RulePage() {
  // The tenant is in the path; a link without one still opens the rule when one tenant has it.
  const { tenant, platform = '', datasource = '' } = useParams();
  const name = `${platform}/${datasource}`;
  usePageTitle(name);
  const api = useApi();
  const all = useRules();
  // Opened from a list: show the rule the list already has while it loads.
  // Refresh reads the sinks now; the polling in between answers from the last read.
  const refreshing = useRef(false);
  const rule = useQuery(`rule:${tenant ?? ''}:${name}`, a => {
    const fresh = refreshing.current;
    refreshing.current = false;
    return a.getRule(name, tenant, { fresh });
  }, {
    placeholder: () => peekQuery<RuleList>(api, 'rules')?.rules.find(r => r.name === name && (!tenant || r.tenant === tenant)),
  });
  const session = useQuery('auth:session', a => a.getSession(), { poll: false });
  const notify = useToast();
  // An administrator (or anyone, when sign-in is off) may drop an environment no branch feeds any more from the record.
  const canForget = !!session.data && (!session.data.enabled || !!session.data.admin);
  const forget = async (env: string) => {
    try {
      await api.forgetEnvironment(name, env, tenant);
      notify({ tone: 'good', title: `${env} forgotten`, body: 'Its events and tasks stay in their lists.' });
      rule.reload();
    } catch (err) {
      notify({ tone: 'critical', title: `Couldn't forget ${env}`, body: (err as Error).message });
    }
  };
  const [params, setParams] = useSearchParams();
  const [pinned, togglePin] = usePinned();
  const [sync, setSync] = useState<{ envs?: string[]; dryRun: boolean } | null>(null);
  const [ruleTab, setRuleTab] = useState<RuleTab>('overview');
  const [keysEnv, setKeysEnv] = useState<string>();

  const setParam = (changes: Record<string, string | null>) => {
    const p = new URLSearchParams(params);
    for (const [k, v] of Object.entries(changes)) v === null ? p.delete(k) : p.set(k, v);
    setParams(p, { replace: true });
  };

  if (rule.error && !rule.data) {
    const status = isNotAvailable(rule.error) ? undefined : (rule.error as { status?: number }).status;
    const missing = status === 404;
    const sameName = (all.data ?? []).filter(r => r.name === name);
    return (
      <div className="card">
        {status === 409 && sameName.length > 1 ? (
          <EmptyState icon="rules" title={`${name} exists in several tenants`} action={<Link className="btn btn--sm" to="/rules">All rules</Link>}>
            Choose one:{' '}
            {sameName.map((r, i) => (
              <span key={r.tenant}>
                {i > 0 && ', '}
                <Link to={ruleHref(r)}>{r.tenant}</Link>
              </span>
            ))}
          </EmptyState>
        ) : missing ? (
          <EmptyState icon="rules" title={`No rule named ${name}`} action={<Link className="btn btn--sm" to="/rules">All rules</Link>}>
            It may have been removed from the bundle.
          </EmptyState>
        ) : (
          <ErrorState error={rule.error} what="this rule" onRetry={rule.reload} />
        )}
      </div>
    );
  }
  if (!rule.data) return <LoadingRows rows={4} height={110} />;

  const r = rule.data;
  if (r.refused) return <RefusedRule rule={r} />;
  // Compare is for a database: two environments' migrations, tables and indexes side by side.
  const canCompare = COMPARABLE_SINKS.includes(r.sinkType) && r.targets.filter(t => diffable(t).can).length > 1;
  const wanted = params.get('tab') as EnvTab;
  const envTab = ENV_TABS.includes(wanted) && (wanted !== 'compare' || canCompare) ? wanted : 'environments';
  const openEnv = r.targets.some(t => t.env === params.get('env')) ? params.get('env')! : undefined;
  const envView = ENV_VIEWS.includes(params.get('view') as EnvView) ? (params.get('view') as EnvView) : 'summary';
  const keyFilter = KEY_FILTERS.includes(params.get('keys') as KeyFilter) ? (params.get('keys') as KeyFilter) : 'all';
  const color = ruleColor(r) as HeroColor;
  const rights = runRights(r);
  const openSync = (envs?: string[], dryRun = false) => setSync({ envs, dryRun });
  const sorted = [...r.targets].sort(
    (a, b) => SYNC_RANK[targetSync(a)] - SYNC_RANK[targetSync(b)] || DRIFT_SEVERITY.indexOf(a.drift) - DRIFT_SEVERITY.indexOf(b.drift),
  );

  return (
    <div className="page-stack">
      <Hero
        color={color}
        icon={color === 'green' ? 'check' : driftIcon(ruleDrift(r))}
        spin={ruleDrift(r) === 'healing'}
        kind={`Rule · ${SINK_LABEL[r.sinkType]}`}
        name={r.name}
        titleAction={<Star active={isPinned(pinned, r)} onToggle={() => togglePin(r)} label={r.name} />}
        meta={
          <>
            Tenant: {r.tenant} · {repoSummary(r)}
          </>
        }
        lastUpdated={rule.updatedAt ? new Date(rule.updatedAt).toISOString() : undefined}
      />

      {!rights.sync && <Notice tone="info">{rights.reason}</Notice>}

      <div className="action-bar">
        {/* Someone who may not sync still sees Sync, disabled, with the reason; a dry run is its own button (both open the panel). */}
        <button className={rights.sync ? 'abtn abtn--blue' : 'abtn'} onClick={() => openSync()} disabled={!rights.sync} title={rights.reason}>
          <Icon name="refresh" size={14} /> Sync
        </button>
        <button className="abtn abtn--purple" onClick={() => openSync(undefined, true)}>
          <Icon name="play" size={14} /> Dry run
        </button>
        <button className="abtn" onClick={() => { refreshing.current = true; rule.reload(); }} title="Read the sinks now">
          <Icon name="refresh" size={14} className={rule.fetching ? 'spin' : undefined} /> Refresh
        </button>
      </div>

      <RuleStatus rule={r} onRetry={rights.sync ? envs => openSync(envs) : undefined} />

      <Panel title="Environments" subtitle={<>Desired state in Git compared with the current state in {SINK_LABEL[r.sinkType]}</>} id="environments-panel">
        <UTabs
          label="Environments"
          active={envTab}
          onChange={t => setParam({ tab: t === 'environments' ? null : t })}
          tabs={[
            { id: 'environments', label: 'Environments', count: r.targets.length },
            { id: 'keys', label: 'Keys' },
            ...(canCompare ? [{ id: 'compare' as const, label: 'Compare with…' }] : []),
          ]}
        />
        {envTab === 'environments' && (
          <div className="envbox-list">
            {sorted.map(t => (
              <EnvBox
                key={t.env}
                rule={r}
                target={t}
                onOpen={view => setParam({ env: t.env, view: view && view !== 'summary' ? view : null })}
                onSync={dryRun => openSync([t.env], dryRun)}
                onForget={canForget ? () => void forget(t.env) : undefined}
              />
            ))}
          </div>
        )}
        {envTab === 'compare' && <CompareTab rule={r} />}
        {envTab === 'keys' && (
          <KeysTab
            rule={r}
            env={keysEnv ?? sorted.find(t => diffable(t).can)?.env}
            onEnvChange={setKeysEnv}
            filter={keyFilter}
            onFilterChange={f => setParam({ keys: f === 'all' ? null : f })}
            onSync={(e, dryRun) => openSync([e], dryRun)}
          />
        )}
      </Panel>

      <Panel title="Rule" subtitle="How the rule is configured and what it has done" id="rule-panel">
        <UTabs
          label="Rule"
          active={ruleTab}
          onChange={setRuleTab}
          tabs={[
            { id: 'overview', label: 'Overview' },
            { id: 'history', label: 'History' },
            { id: 'events', label: 'Events' },
            { id: 'definition', label: 'Definition' },
          ]}
        />
        {ruleTab === 'overview' && <RuleOverview rule={r} />}
        {ruleTab === 'history' && <RuleHistory rule={r} onShowLog={id => setParam({ run: id })} />}
        {ruleTab === 'events' && <RuleEvents rule={r} />}
        {ruleTab === 'definition' && <DefinitionTab rule={r} />}
      </Panel>

      <EnvPanel
        rule={r}
        env={openEnv}
        view={envView}
        onView={v => setParam({ view: v === 'summary' ? null : v })}
        onClose={() => setParam({ env: null, view: null })}
        onSync={(e, dryRun) => openSync([e], dryRun)}
      />
      <SyncPanel open={!!sync} rule={r} initialEnvs={sync?.envs} initialDryRun={sync?.dryRun} onClose={() => setSync(null)} onChanged={rule.reload} />
      <RunLogPanel rule={r} taskId={params.get('run')} onClose={() => setParam({ run: null })} />
    </div>
  );
}

/** A rule that names no environments, refused when it was loaded: nothing runs it, so it has no environments and no actions. */
function RefusedRule({ rule: r }: { rule: RuleView }) {
  return (
    <div className="page-stack">
      <Hero
        color="red"
        icon="xCircle"
        kind={`Rule · ${SINK_LABEL[r.sinkType]} · refused`}
        name={r.name}
        meta={
          <>
            Tenant: {r.tenant} · {repoSummary(r)}
          </>
        }
      />
      <Notice tone="critical">
        <strong>This rule is refused and not loaded: no push, sync or dry run reaches it.</strong>{' '}
        <span data-testid="refused-reason">{r.refused}</span>
      </Notice>
      <Panel title="Rule" subtitle="How the rule is configured" id="rule-panel">
        <RuleOverview rule={r} />
      </Panel>
    </div>
  );
}

function healText(r: RuleView): React.ReactNode {
  const envs = (d: string) => r.targets.filter(t => t.drift === d).map(t => t.env).join(', ');
  if (r.suspended) return 'Suspended: pushes and self-heal skip this rule. A sync you start still runs.';
  if (!r.selfHeal) return "The watcher doesn't compare this rule with Git. Sync to restore Git values.";
  switch (ruleDrift(r)) {
    case 'heal_failed':
      return `Gave up on ${envs('heal_failed')}. ${r.targets.find(t => t.drift === 'heal_failed')?.driftMessage ?? ''}`;
    case 'drifted':
      return `Restoring ${envs('drifted')} from Git shortly.`;
    case 'healing':
      return `Writing Git values back to ${envs('healing')}.`;
    case 'unknown':
      return `Can't read ${envs('unknown')}.`;
    default:
      return 'Changes made outside Git are put back automatically.';
  }
}

/** Three boxes: is the sink in sync with Git, is self-heal keeping it there, and how the last sync went. */
function RuleStatus({ rule: r, onRetry }: { rule: RuleView; onRetry?: (envs: string[]) => void }) {
  // The count is of what the rule produces: an environment no branch feeds any more is named after it, not counted.
  const leftovers = r.targets.filter(t => t.notFed);
  const produced = r.targets.length - leftovers.length;
  const out = r.targets.filter(t => targetSync(t) === 'OutOfSync');
  const synced = r.targets.filter(t => targetSync(t) === 'Synced').length;
  const drift = ruleDrift(r);
  const failedHeal = r.targets.filter(t => t.drift === 'heal_failed');
  const last = r.targets.filter(t => t.lastSync).sort((a, b) => b.lastSync!.startedAt.localeCompare(a.lastSync!.startedAt))[0];
  const op = last?.lastSync;

  return (
    <div className="statgrid">
      <section className="card stat">
        <div className="stat__label">Sync status</div>
        <div className="stat__value">
          <SyncPill status={ruleSync(r)} large />
        </div>
        <div className="stat__sub">
          {synced} of {produced} environment{produced === 1 ? '' : 's'} match Git
          {out.length > 0 && (
            <>
              {' '}
              · {out.map(t => t.env).join(', ')} differ{out.length === 1 ? 's' : ''}
            </>
          )}
          {leftovers.length > 0 && (
            <>
              {' '}
              · {leftovers.length} no longer synced: {leftovers.map(t => t.env).join(', ')}
            </>
          )}
        </div>
      </section>
      <section className="card stat">
        <div className="stat__label">Self-heal</div>
        <div className="stat__value">
          {r.suspended ? (
            <span className="pill pill--gray pill--lg">Suspended</span>
          ) : !r.selfHeal ? (
            <span className="pill pill--gray pill--lg">Off</span>
          ) : drift === 'in_sync' ? (
            <span className="pill pill--green pill--lg">
              <Icon name="checkCircle" size={15} strokeWidth={2.2} /> Watching
            </span>
          ) : (
            <DriftPill state={drift} large />
          )}
        </div>
        <div className="stat__sub">{healText(r)}</div>
        {failedHeal.length > 0 && onRetry && (
          <button className="abtn abtn--red stat__action" onClick={() => onRetry(failedHeal.map(t => t.env))}>
            <Icon name="refresh" size={13} /> Retry sync
          </button>
        )}
      </section>
      <section className="card stat">
        <div className="stat__label">Last sync</div>
        <div className="stat__value">{op ? <OpPill state={op.state} large /> : <span className="pill pill--gray pill--lg">Never</span>}</div>
        <div className="stat__sub">
          {op ? (
            <>
              {last.env} · <Timestamp iso={op.finishedAt ?? op.startedAt} /> · {TRIGGER[op.trigger]}
              {last.revision && (
                <>
                  {' '}
                  · to <span className="mono">{last.revision.slice(0, 7)}</span>
                </>
              )}
              <Link to={taskHref(op.taskId)} className="stat__link">
                {op.error ?? (op.state === 'SUCCEEDED' ? `${writtenSentence(op.written, op.unchanged ?? 0)}${op.pruned ? `, ${op.pruned} pruned` : ''}` : op.message)}
              </Link>
            </>
          ) : (
            'Nothing has been written by varTrack yet.'
          )}
        </div>
      </section>
    </div>
  );
}

function RuleOverview({ rule: r }: { rule: RuleView }) {
  return (
    <div className="stack" style={{ gap: 20 }}>
      <dl className="facts">
        <div>
          <dt>Platform</dt>
          <dd>{r.platform}</dd>
        </div>
        <div>
          <dt>Datasource</dt>
          <dd>
            <span className="mono">{r.datasource}</span> <span className="muted">({SINK_LABEL[r.sinkType]})</span>
          </dd>
        </div>
        {(r.updateStrategy || r.dataStructure) && (
          <div>
            <dt>Stores</dt>
            <dd className="mono">{[r.updateStrategy?.replace('STRATEGY_', ''), r.dataStructure].filter(Boolean).join(' · ')}</dd>
          </div>
        )}
        <div>
          <dt>Repositories</dt>
          <dd>{repoSummary(r)}</dd>
        </div>
        <div>
          <dt>File</dt>
          <dd className="mono">{fileSummary(r)}</dd>
        </div>
        <div>
          <dt>Destination template</dt>
          <dd className="mono">{r.destinationTemplate}</dd>
        </div>
        <div>
          <dt>Sync mode</dt>
          <dd className="mono">{r.syncMode}</dd>
        </div>
        <div>
          <dt>Self-heal</dt>
          <dd>{r.selfHeal ? 'On — drift is restored from Git automatically' : "Off — the watcher doesn't poll this rule"}</dd>
        </div>
        <div>
          <dt>Prune</dt>
          <dd>
            {r.prune.enabled ? 'On' : 'Off'}
            {r.prune.protection.length > 0 && (
              <span className="muted">
                {' '}
                · protects {r.prune.protection.map(p => <code key={p} style={{ marginRight: 4 }}>{p}</code>)}
              </span>
            )}
          </dd>
        </div>
        <div>
          <dt>Secret manager</dt>
          <dd>{r.secretManager ?? <span className="muted">none</span>}</dd>
        </div>
      </dl>
      <div className="stack stack--tight">
        <span className="section-label">How environments are resolved</span>
        <p className="muted" style={{ fontSize: 13 }}>
          When a push arrives, varTrack picks the environment from the first step that matches.
        </p>
        <ResolutionSteps rule={r} />
        <NoFallback />
      </div>
    </div>
  );
}

function RuleHistory({ rule, onShowLog }: { rule: RuleView; onShowLog: (taskId: string) => void }) {
  const tasks = useQuery(`tasks:${rule.tenant}:${rule.name}`, api => api.listTasks({ rule: rule.name, tenant: rule.tenant, limit: 100 }));
  const [env, setEnv] = useState('all');
  if (tasks.error && !tasks.data) return <ErrorState compact error={tasks.error} what="sync history" onRetry={tasks.reload} />;
  if (!tasks.data) return <LoadingRows rows={3} height={60} />;
  const shown = tasks.data.filter(t => env === 'all' || t.env === env);
  return (
    <div className="stack">
      {rule.targets.length > 1 && (
        <Segmented label="Environment" value={env} onChange={setEnv} options={[{ value: 'all', label: 'All' }, ...rule.targets.map(t => ({ value: t.env, label: t.env }))]} />
      )}
      {shown.length ? <HistoryTimeline tasks={shown} showEnv={env === 'all'} onShowLog={onShowLog} /> : <EmptyState compact icon="tasks" title="No syncs yet" />}
    </div>
  );
}

function RuleEvents({ rule }: { rule: RuleView }) {
  const events = useQuery(`events:${rule.tenant}:${rule.name}`, api => api.listEvents({ rule: rule.name, tenant: rule.tenant, limit: 200 }));
  if (events.error && !events.data) return <ErrorState compact error={events.error} what="events" onRetry={events.reload} />;
  if (!events.data) return <LoadingRows rows={4} height={30} />;
  if (events.data.length === 0) return <EmptyState compact icon="activity" title="No events for this rule" />;
  return <div>{asGroups(events.data).map(g => <EventRow key={g.event.id} group={g} showSubject={false} />)}</div>;
}
