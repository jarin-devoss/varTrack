// Domain types shared by every screen. Field names follow the CUE bundle /
// proto model where one exists, camel-cased for TypeScript.

export type SinkType =
  | 'mongo'
  | 'redis'
  | 'zookeeper'
  | 's3'
  | 'configmap'
  | 'helm'
  | 'linux_server'
  | 'git'
  | 'sql'
  | 'oci';

export type SyncMode = 'AUTO' | 'GIT_UPSERT_ALL' | 'GIT_SMART_REPAIR';

export type TaskState = 'PENDING' | 'RUNNING' | 'SUCCEEDED' | 'FAILED' | 'RETRYING';

/** Drift state of one environment target, as reported by the watcher. */
export type DriftState = 'in_sync' | 'drifted' | 'healing' | 'heal_failed' | 'not_watched' | 'unknown' | 'missing';

/** Per-file outcome of a sync task (orchestrator SyncResult.status). */
export type FileStatus =
  | 'ok'
  | 'empty'
  | 'validation_failed'
  | 'error'
  | 'skipped'
  | 'aborted'
  | 'partial'
  | 'rolled_back';

/** What started a task. */
export type TaskTrigger = 'webhook' | 'git_poll' | 'cli' | 'self_heal' | 'ui';

export interface PruneConfig {
  enabled: boolean;
  protection: string[];
}

export interface Rule {
  /** `platform/name` — the identity the services use for a rule. The name is the datasource unless the rule has its own. */
  name: string;
  tenant: string;
  platform: string;
  /** The server the rule writes to: a bundle datasource, `{type}` or `{type}-{tag}`. Several rules may share one. */
  datasource: string;
  sinkType: SinkType;
  repositories: string[];
  excludeRepositories: string[];
  fileName?: string;
  filePathMap: Record<string, string>;
  branchMap: Record<string, string>;
  branchAsEnv: boolean;
  prAsEnv: boolean;
  tagAsEnv: boolean;
  destinationTemplate: string;
  /** How the rule stores its values (`STRATEGY_KEY_VALUE`, ...); empty when it does not say. */
  updateStrategy?: string;
  /** A Redis rule's structure (`HASH`, `STRING`, `JSON`); empty when it does not say. */
  dataStructure?: string;
  syncMode: SyncMode;
  /** Which commit a push to a branch applies; NEWEST when absent. */
  applyCommit?: string;
  selfHeal: boolean;
  /** Pushes and self-heal skip the rule; syncs started by hand still run. */
  suspended?: boolean;
  prune: PruneConfig;
  secretManager?: string;
}

export interface SyncSummary {
  taskId: string;
  state: TaskState;
  trigger: TaskTrigger;
  startedAt: string;
  finishedAt?: string;
  written: number;
  /** Keys a smart repair found already as Git has them and did not write. */
  unchanged?: number;
  pruned: number;
  message: string;
  /** First file error of a failed sync. */
  error?: string;
  /** A database environment that waits for another (the rule's `after`): what that one lacks. Nothing was written. */
  waiting?: string;
}

/** One resolved environment of a rule: where a Git ref lands in the sink. */
export interface Target {
  env: string;
  repository: string;
  /** Git ref that resolves to this environment (branch, tag or `pr-N`). */
  ref: string;
  /** destination_template with {tenant}/{env} substituted. */
  destination: string;
  revision?: string;
  commitMessage?: string;
  author?: string;
  keyCount: number;
  drift: DriftState;
  driftDetectedAt?: string;
  driftedKeys?: number;
  /** Last watcher error: failed snapshot or exhausted heal attempts. */
  driftMessage?: string;
  lastPolledAt?: string;
  lastSync?: SyncSummary;
  /** The branch whose files land in this environment: what a Sync or Dry run reads. */
  fedBy?: string;
  /** Why no branch feeds this environment any more (an earlier version of the rule wrote it): it cannot be synced. */
  notFed?: string;
}

export interface RuleView extends Rule {
  targets: Target[];
  /** False when the signed-in user can read the rule's repositories but not write to them: dry runs only. */
  canSync?: boolean;
  /**
   * Set when the rule was refused as it was loaded: it names no environments, so nothing runs it and it has none. Says why,
   * and how to fix it. A refused rule has no environments and no actions.
   */
  refused?: string;
}

/** What a dry run found a sync would do to one environment's file, key by key (a secret is counted, never compared). */
export interface WouldChange {
  /** Keys the sink lacks (the first 200; `addedCount` is how many). */
  added?: string[];
  addedCount?: number;
  changed?: Array<{ key: string; from: string; to: string }>;
  changedCount?: number;
  unchanged?: number;
  secrets?: number;
  /** Keys the sink cannot show (write-only). */
  unreadable?: number;
  /** Why the sink could not be compared; the dry run itself still ran. */
  error?: string;
}

export interface FileResult {
  file: string;
  env: string;
  status: FileStatus;
  syncMode: string;
  written: number;
  /** Keys a smart repair found already as Git has them and did not write. */
  unchanged?: number;
  /** Said when a smart repair could not read the store and wrote every key (syncMode then reads GIT_UPSERT_ALL). */
  syncNote?: string;
  pruned: number;
  rootKey?: string;
  error?: string;
  /** Dry-run only. */
  keys?: number;
  /** ok, warn, failed, or none (no schema checked the file). */
  validation?: string;
  /** The schema that checked it (its path in the schema repository, or "none") and where the choice came from. */
  schema?: string;
  schemaSource?: string;
  schemaNote?: string;
  /** Why the schema's check failed, when it did and the file was still read. */
  validationError?: string;
  sample?: Record<string, string>;
  /** Dry-run only: what a sync would add or change. */
  wouldChange?: WouldChange;
}

export interface Task {
  taskId: string;
  /** The tenant the task ran for; every tenant's tasks come in one list. */
  tenant?: string;
  state: TaskState;
  message: string;
  trigger: TaskTrigger;
  rule?: string;
  datasource: string;
  env?: string;
  repository?: string;
  ref?: string;
  revision?: string;
  /** The commit a push named, when a newer one of its branch (revision) was applied instead. */
  pushedRevision?: string;
  submittedBy?: string;
  dryRun: boolean;
  createdAt: string;
  /** When the gateway got the delivery, and when it was put on the queue (a task its sender did not time has neither). */
  receivedAt?: string;
  queuedAt?: string;
  /** Seconds the task waited: `queue` before a worker started it, `lock` for the sync locks, `slot` for a slot of a sync limit. */
  waited?: { queue?: number; lock?: number; slot?: number };
  finishedAt?: string;
  files: FileResult[];
  /** A dry run's report of what a sync would delete, per environment (empty when nothing, or when the rule does not prune). */
  wouldPrune?: Record<string, string[]>;
  /** Live mode: task looked up by id carries only what the server returns. */
  partial?: boolean;
}

export type EventType = 'Normal' | 'Warning';

export type EventReason =
  | 'WebhookReceived'
  | 'PushFound'
  | 'SyncStarted'
  | 'SyncSucceeded'
  | 'SyncFailed'
  | 'ValidationFailed'
  | 'KeysPruned'
  | 'PruneFailed'
  | 'PruneSkipped'
  | 'FileLetGo'
  | 'ShapeChanged'
  | 'SharedKeySpace'
  | 'DriftDetected'
  | 'HealSucceeded'
  | 'HealFailed'
  | 'SchemaRefreshed'
  | 'RuleRefused'
  | 'SyncWaiting'
  | 'DatabaseAdopted'
  | 'MigrationFound'
  | 'DefinitionChanged'
  | 'DefinitionDropped';

export interface VtEvent {
  id: string;
  /** The tenant the event belongs to; every tenant's events come in one list. */
  tenant?: string;
  time: string;
  type: EventType;
  reason: EventReason;
  rule?: string;
  env?: string;
  taskId?: string;
  message: string;
}

/** unreadable: write-only in the sink (a write-only sensitive value); ignored: matches the rule's drift_ignore. */
export type KeyState = 'synced' | 'drifted' | 'missing' | 'unmanaged' | 'unreadable' | 'ignored';

/** One object two environments' databases do not hold alike: `state` says which one has it, or that both do, differently. */
export interface EnvironmentDifference {
  object: string;
  state: 'only_a' | 'only_b' | 'differs';
  message: string;
}

/** What `GET …/targets/{env}/compare?with_target=…` answers: the database of `a` against the database of `b`. */
export interface EnvironmentComparison {
  a: string;
  b: string;
  same: boolean;
  /** How many objects differ; `differences` lists the first 200. */
  count: number;
  /** How many objects each database holds. */
  objects: [number, number];
  differences: EnvironmentDifference[];
}

/** One step in a database's own history: a migration, a definition made, or a MongoDB data migration. */
export interface DatabaseHistoryRow {
  /** The history table's id: `0002_add_phone`, `definition:active_users`. */
  id: string;
  kind: 'migration' | 'definition' | 'data migration';
  /** What a person calls it: `0002_add_phone`, `view active_users`. */
  label: string;
  /** How it came to be: ran, found, adopted, defined; for MongoDB ran, or started (never finished). */
  how: string;
  commit: string;
  appliedAt: string;
  tookMs: number;
  file: string;
  sha256: string;
  /** MongoDB: the collection a data migration changed, and how many documents it matched and changed. */
  collection?: string;
  matched?: number | null;
  modified?: number | null;
}

/** What `GET …/targets/{env}/history` answers: the rows of the database's history table, newest first. */
export interface DatabaseHistory {
  /** False for a rule that keeps no history table (config values rather than a database's structure). */
  supported: boolean;
  rows: DatabaseHistoryRow[];
  /** How many rows the table holds; `rows` is the newest of them. */
  total: number;
  /** The shape of the database as of the last sync, when varTrack keeps one. */
  shape: { commit: string; appliedAt: string } | null;
  error: string | null;
}

/** One flattened key of a target, Git value next to the live sink value. */
export interface KeyEntry {
  key: string;
  gitValue?: string;
  liveValue?: string;
  secret: boolean;
  protected: boolean;
  state: KeyState;
  sourceFile: string;
  /** Why it is shown when Git does not hold it: a file the rule no longer reads left it in the sink. */
  reason?: string;
  /** A view or function varTrack made that was changed or dropped by hand: what changed can be shown (`definitionChange`). */
  detail?: 'definition';
  /** With `detail`: view or function. */
  kind?: string;
}

/** What `GET …/targets/{env}/definitions/{name}` answers: a definition as Git has it, as the database made it, and now. */
export interface DefinitionChange {
  kind: string;
  state: 'changed' | 'dropped' | 'same';
  /** Git's text as written. */
  git: string;
  /** The database's own text right after varTrack made it: the side to compare `now` with. */
  madeAs: string;
  /** The database's text now; null when it was dropped. */
  now: string | null;
  /** A text was cut at 200,000 characters. */
  truncated: boolean;
  /** Whether the rule makes it again by itself. */
  selfHeal: boolean;
}

export type ServiceName = 'gateway' | 'orchestrator' | 'watcher';
export type ServiceStatus = 'up' | 'degraded' | 'down' | 'unknown';

export interface ServiceHealth {
  name: ServiceName;
  status: ServiceStatus;
  checks: Record<string, string>;
  checkedAt: string;
  error?: string;
}

/** A rule is identified by its tenant, platform and name. */
export interface RuleRef {
  tenant: string;
  /** `platform/name`. */
  name: string;
}

export interface DatasourceView {
  name: string;
  type: SinkType;
  endpoint: string;
  detail: Record<string, string>;
  rules: RuleRef[];
}

export interface PlatformView {
  name: string;
  endpoint: string;
  pushEvent: string;
  prEvent: string;
}

/** Rules the signed-in user cannot see for want of a connection: a count per platform, nothing more. */
export interface HiddenRules {
  platform: string;
  rules: number;
}

/** Every rule the viewer may see, of every tenant, and how many more a connection would show. */
export interface RuleList {
  rules: RuleView[];
  hidden: HiddenRules[];
}

export interface BundleView {
  /** The tenants the viewer can see rules of. */
  tenants: string[];
  platforms: PlatformView[];
  datasources: DatasourceView[];
  secretManagers: { name: string; type: string; endpoint: string }[];
  /** The schema repository of each tenant the viewer sees. */
  schemaRepos: { tenant: string; platform: string; repo: string; branch: string }[];
}

export interface SyncRequest {
  rule: string;
  /** Needed only when the rule name exists in several tenants. */
  tenant?: string;
  envs: string[];
  dryRun: boolean;
  prune: boolean;
  /** Write every key, also what the store already holds (a Helm release gets a new revision). */
  writeAll?: boolean;
  /** A dry run started only to learn what a sync would delete: it is not listed among the tasks. */
  preview?: boolean;
}

export interface ValidateRequest {
  filePath: string;
  content: string;
  /** The rule whose schema checks the file: its name, which is its datasource unless it has its own. */
  rule?: string;
  /** The tenant whose schema registry checks the file. */
  tenant?: string;
  /** Needed only when rules of one name are on several platforms. */
  platform?: string;
}

export interface ValidateResult {
  status: 'ok' | 'warn' | 'failed';
  messages: string[];
  keyCount: number;
}

export interface CliSyncRequest {
  /** The rule to sync with: its name, which is its datasource unless it has its own. */
  rule: string;
  /** The tenant the sync is for. */
  tenant?: string;
  env: string;
  filePath: string;
  content: string;
  dryRun: boolean;
  label?: string;
  /** Needed only when rules on several platforms write to the datasource. */
  platform?: string;
}

export interface EventQuery {
  rule?: string;
  /** Narrows to one tenant; the rule name alone can exist in several. */
  tenant?: string;
  limit?: number;
}

export interface TaskQuery {
  rule?: string;
  /** Narrows to one tenant; the rule name alone can exist in several. */
  tenant?: string;
  limit?: number;
}

export type AuthProvider = 'github' | 'gitea';

export interface SessionUser {
  login: string;
  name: string;
  email: string;
  avatarUrl: string;
  isAdmin: boolean;
}

/** A Git platform users can sign in with. */
export interface AuthPlatform {
  /** Bundle platform name, e.g. "gitea" or "github-enterprise". */
  platform: string;
  provider: AuthProvider;
  /** The rest only once signed in. */
  providerUrl?: string;
  /** This session has an account on it. */
  connected?: boolean;
  user?: SessionUser;
  /** Rules of every tenant on this platform (visible ones and not). */
  rules?: number;
}

/** Single sign-on with the Git platforms (GET /v1/auth/session). */
export interface AuthSession {
  /** Sign-in is required; without it every rule is visible to everyone. */
  enabled: boolean;
  authenticated: boolean;
  platforms: AuthPlatform[];
  /** The account signed in with first. */
  user?: SessionUser;
  primary?: string;
  startedAt?: string;
  /** In UI_AUTH_ADMINS: sees every rule. */
  admin?: boolean;
  /** Sign-in is configured but cannot work. */
  error?: string;
}
