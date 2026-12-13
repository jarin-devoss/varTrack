import { expect, test, as, unique } from '../fixtures';
import { CONFIG_REPO, Gitea } from '../fixtures/gitea';
import { TasksPage } from '../pages/TasksPage';

/**
 * The Tasks page: every sync, newest first, with filters, a lookup by ID, rows that open to their files, and a list that
 * follows a task started elsewhere. The spec starts one task of each kind it needs (works, dry run, fails) through the API
 * as the admin, then reads them as a reader.
 * covers: route:/tasks, action:tasks.filter.state, action:tasks.filter.trigger, action:tasks.search, action:tasks.clear,
 * action:tasks.statusbar, action:tasks.lookup, action:tasks.row.open, action:tasks.link.task, action:tasks.link.rule,
 * state:tasks.empty-filter, state:task.dryrun, state:task.failed, state:task.succeeded, state:tasks.live
 */
const RULE = 'gitea/redis-string'; // strict_validation; develop reads app-settings.yaml on develop

/** The tasks the test reads, made (once per run) by the `made` fixture. */
let ids = { ok: '', dry: '', failed: '' };

test.describe('reading the tasks', () => {
  test.use(as('reader'));

  test.beforeEach(async ({ page, made }) => {
    ids = { ok: await made.ok(), dry: await made.dry(), failed: (await made.failed()).id };
    await new TasksPage(page).open();
  });

  test('lists the tasks newest first with their state, and the count says how many', async ({ page, api }) => {
    const tasks = new TasksPage(page);
    const all = await api.tasks(300);
    expect(all.length).toBeGreaterThan(2);
    await expect(tasks.count).toContainText(`${all.length} tasks`);
    const listed = await tasks.listed();
    expect(listed.slice(0, 5)).toEqual(all.slice(0, 5).map(t => t.taskId.slice(0, 8)));

    await expect(tasks.row(ids.ok)).toContainText('Succeeded');
    await expect(tasks.row(ids.failed)).toContainText('Failed');
    await expect(tasks.row(ids.dry)).toContainText('Dry run');
  });

  test('the State filter keeps one state, the status bar offers the same filter, and both live in the URL', async ({ page, api }) => {
    const tasks = new TasksPage(page);
    const failed = (await api.tasks(300)).filter(t => t.state === 'FAILED');
    expect(failed.length).toBeGreaterThan(0);

    await tasks.filter('State').selectOption({ label: 'Failed' });
    await expect(page).toHaveURL(/[?&]state=FAILED/);
    await expect(tasks.count).toContainText(`${failed.length} task`);
    await expect(tasks.rows.locator('.pill', { hasText: /^Failed$/ })).toHaveCount(failed.length);
    await expect(tasks.row(ids.failed)).toBeVisible();
    await expect(tasks.row(ids.ok)).toHaveCount(0);

    await tasks.clearFilters.click();
    await expect(page).not.toHaveURL(/state=/);
    await page.locator('.status-chart__legend').getByRole('button', { name: /^Succeeded/ }).click();
    await expect(page).toHaveURL(/[?&]state=SUCCEEDED/);
    await expect(tasks.row(ids.ok)).toBeVisible();
  });

  test('the Trigger filter keeps the tasks started from the UI', async ({ page, api }) => {
    const tasks = new TasksPage(page);
    const manual = (await api.tasks(300)).filter(t => t.trigger === 'ui');
    expect(manual.length).toBeGreaterThan(0);
    await tasks.filter('Trigger').selectOption({ label: 'Manual' });
    await expect(page).toHaveURL(/[?&]trigger=ui/);
    await expect(tasks.count).toContainText(`${manual.length} task`);
    await expect(tasks.row(ids.ok)).toBeVisible();
  });

  test('the Trigger filter offers every way a task starts, and each lists the task that was started that way', async ({ page, api, adminApi, gitea, stack, stores }) => {
    const tasks = new TasksPage(page);
    // one task of each kind, made here: a push, the CLI, the UI (above), a self-heal the watcher is asked to make, and a
    // commit whose webhook is never sent, which the Git poll finds
    const settings = (await gitea.read(CONFIG_REPO, 'app-settings.yaml', 'develop'))!;
    const started = {
      webhook: await stack.push('redis-string', 'develop', await gitea.head(CONFIG_REPO, 'develop')),
      cli: await adminApi.cliDryRun(await Gitea.tokenFor('demo-admin', 'VarTrack123'), 'redis-string', 'develop', settings),
      ui: ids.ok,
      self_heal: '',
      git_poll: '',
    };
    const [seed] = await adminApi.sync('gitea/mongo', ['staging']);
    await adminApi.succeeded(seed);
    // an earlier spec's heals are not this one's: only a self-heal task that was not there before the change is
    const earlier = new Set((await adminApi.tasks(300)).filter(t => t.trigger === 'self_heal').map(t => t.taskId));
    stores.mongoSet('ui-mongo', 'staging', 'api.rate_limit', unique('outside'));
    // asked to look now; the watcher heals on its own poll too, and either way the heal is a task
    await stack.checkNow('gitea', 'mongo');
    await expect.poll(async () => {
      started.self_heal = (await adminApi.tasks(300)).find(t => t.trigger === 'self_heal' && !earlier.has(t.taskId))?.taskId ?? '';
      return started.self_heal;
    }, { timeout: 30_000, message: 'the heal is a task' }).not.toBe('');
    // The regression that ran on this stack holds the Git poll back (the lock of its one pass an interval): let go here.
    await adminApi.finished(started.webhook);
    const missed = await gitea.put(CONFIG_REPO, 'app-settings.yaml', `${settings}# ${unique('poll')}\n`, 'e2e: a push nobody is told about', 'develop');
    stores.redis(0, 'DEL', 'vt:git-poll:pass');
    await expect.poll(async () => {
      started.git_poll = (await adminApi.tasks(300)).find(t => t.trigger === 'git_poll' && t.rule === RULE && t.revision === missed)?.taskId ?? '';
      return started.git_poll;
    }, { timeout: 60_000, message: 'the Git poll syncs the commit' }).not.toBe('');
    stores.redis(0, 'SET', 'vt:git-poll:pass', 'held by the browser tests', 'EX', '86400');
    stores.redis(0, 'DEL', 'vt:git-poll:status');
    for (const id of [started.webhook, started.cli, started.self_heal, started.git_poll]) await adminApi.finished(id);

    await tasks.open();
    const options = await tasks.filter('Trigger').locator('option').allInnerTexts();
    expect(options).toEqual(['Any trigger', 'Git push', 'Git poll', 'CLI', 'Self-heal', 'Manual']);
    for (const [label, trigger] of [['Git push', 'webhook'], ['Git poll', 'git_poll'], ['CLI', 'cli'], ['Self-heal', 'self_heal'], ['Manual', 'ui']] as const) {
      const expected = (await api.tasks(300)).filter(t => t.trigger === trigger);
      await tasks.filter('Trigger').selectOption({ label });
      await expect(page).toHaveURL(new RegExp(`[?&]trigger=${trigger}`));
      await expect(tasks.count).toContainText(`${expected.length} task`);
      await expect(tasks.row(started[trigger])).toBeVisible();
    }
  });

  test('searching matches the task ID, the rule and the environment, and says so when nothing matches', async ({ page }) => {
    const tasks = new TasksPage(page);
    await tasks.search.fill(ids.failed.slice(0, 8));
    await expect(tasks.rows).toHaveCount(1);
    await expect(tasks.row(ids.failed)).toBeVisible();

    await tasks.search.fill('redis-string');
    await expect(tasks.rows.first()).toContainText('redis-string');
    for (const row of await tasks.rows.all()) await expect(row).toContainText('redis-string');

    await tasks.search.fill('no task was ever started like this');
    await expect(page.getByText('No tasks match')).toBeVisible();
    await expect(tasks.rows).toHaveCount(0);

    await tasks.clearFilters.click();
    await expect(tasks.rows.first()).toBeVisible();
    await expect(tasks.search).toHaveValue('');
  });

  test('a row opens to the pipeline stages and files, and offers the task and the rule', async ({ page }) => {
    const tasks = new TasksPage(page);
    await tasks.toggle(ids.failed).click();
    const details = tasks.row(ids.failed).locator('.rowx__details');
    await expect(details.getByLabel('Pipeline stages')).toContainText('Parse & validate');
    await expect(details.getByText(ids.failed, { exact: true })).toBeVisible();
    await expect(details.getByLabel('Pipeline stages')).toContainText('Parse & validate(failed)');
    await expect(details.getByLabel('Pipeline stages')).toContainText('Write to sink(skipped)');

    await expect(details.getByRole('link', { name: 'Open rule' })).toHaveAttribute('href', `/rules/demo/${RULE}`);
    await details.getByRole('link', { name: 'Open task' }).click();
    await expect(page).toHaveURL(new RegExp(`/tasks/${ids.failed}`));
  });

  test('the name of a row opens the task', async ({ page }) => {
    const tasks = new TasksPage(page);
    await tasks.row(ids.ok).getByRole('link').first().click();
    await expect(page).toHaveURL(new RegExp(`/tasks/${ids.ok}`));
  });

  test('Open task by ID opens that task, and is off until something is typed', async ({ page }) => {
    const tasks = new TasksPage(page);
    await expect(tasks.lookupOpen).toBeDisabled();
    await tasks.lookupInput.fill(ids.dry);
    await expect(tasks.lookupOpen).toBeEnabled();
    await tasks.lookupInput.press('Enter');
    await expect(page).toHaveURL(new RegExp(`/tasks/${ids.dry}`));
  });

  test('a task started by someone else appears in the list without reloading', async ({ page, adminApi }) => {
    const tasks = new TasksPage(page);
    const before = await tasks.listed();
    const [started] = await adminApi.sync(RULE, ['develop'], { dryRun: true });
    expect(before).not.toContain(started.slice(0, 8));
    // the page polls every few seconds
    await expect(tasks.row(started)).toBeVisible({ timeout: 20_000 });
  });
});
