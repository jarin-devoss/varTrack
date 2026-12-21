// @vitest-environment jsdom
/**
 * A definition changed by hand: the Keys tab offers what changed, as the database's own text from when varTrack made it
 * against its text now, with Git's text beside it, and says what the rule does about it.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiProvider, type VarTrackApi } from '../../api';
import type { DefinitionChange as Change, KeyEntry } from '../../api/types';
import { makeKey, makeRule, makeSync, makeTarget } from '../../test/builders';
import { DefinitionChange, whatToDo } from './DefinitionChange';
import { KeysTab } from './KeysTab';

afterEach(cleanup);

const rule = (selfHeal = false) => makeRule({
  name: 'gitea/sql-pg', tenant: 'acme', sinkType: 'sql', updateStrategy: 'STRATEGY_SCHEMA', selfHeal,
  targets: [makeTarget({ env: 'live', lastSync: makeSync() })],
});

const MADE = 'SELECT users.id,\n    users.email\n   FROM users\n  WHERE (users.email <> \'\'::text);';
const NOW = 'SELECT users.id,\n    users.email\n   FROM users\n  WHERE (users.id > 100);';

const change = (more: Partial<Change> = {}): Change => ({
  kind: 'view', state: 'changed', git: "SELECT id, email FROM users WHERE email <> ''", madeAs: MADE, now: NOW, truncated: false,
  selfHeal: false, ...more,
});

function panel(read: VarTrackApi['definitionChange'], selfHeal = false) {
  const api = { definitionChange: read } as unknown as VarTrackApi;
  return render(<ApiProvider api={api}><DefinitionChange rule={rule(selfHeal)} env="live" definition="active_users" /></ApiProvider>);
}

describe('A definition changed by hand', () => {
  it('shows only the lines the hand changed, with the lines around them', async () => {
    const read = vi.fn().mockResolvedValue(change());
    panel(read);
    expect(await screen.findByText("WHERE (users.email <> ''::text);", { exact: false })).toBeTruthy();
    expect(screen.getByText('WHERE (users.id > 100);', { exact: false })).toBeTruthy();
    expect(read).toHaveBeenCalledWith('gitea/sql-pg', 'live', 'active_users', 'acme');
    expect(screen.getByLabelText('removed')).toBeTruthy();
    expect(screen.getByLabelText('added')).toBeTruthy();
  });

  it('offers Git\'s text as written on its own tab', async () => {
    panel(vi.fn().mockResolvedValue(change()));
    await screen.findByText('The change');
    fireEvent.click(screen.getByRole('button', { name: 'Git' }));
    expect(screen.getByText("SELECT id, email FROM users WHERE email <> ''")).toBeTruthy();
  });

  it('says what to do: self-heal puts it back, and without it a sync does not', async () => {
    panel(vi.fn().mockResolvedValue(change({ selfHeal: true })), true);
    expect(await screen.findByText(/Self-heal puts it back from Git at the watcher's next check/)).toBeTruthy();
    cleanup();
    panel(vi.fn().mockResolvedValue(change()), false);
    expect(await screen.findByText(/Sync live does not put it back while self-heal is off/)).toBeTruthy();
    expect(whatToDo(false, 'live', 'dropped')).toMatch(/does not make it again/);
    expect(whatToDo(true, 'live', 'same')).toBe('');
  });

  it('marks every line of a dropped definition as removed, and says nothing changed when it reads the same', async () => {
    panel(vi.fn().mockResolvedValue(change({ state: 'dropped', now: null })));
    expect(await screen.findByText(/Not in the database/)).toBeTruthy();
    expect(screen.getAllByLabelText('removed').length).toBe(4);
    cleanup();
    panel(vi.fn().mockResolvedValue(change({ state: 'same', now: MADE })));
    expect(await screen.findByText(/No difference now/)).toBeTruthy();
  });

  it('folds long unchanged runs and shows them all on request', async () => {
    const long = Array.from({ length: 30 }, (_, i) => `col${i},`).join('\n');
    panel(vi.fn().mockResolvedValue(change({ madeAs: `${long}\nA`, now: `${long}\nB` })));
    expect(await screen.findByText(/unchanged lines/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }));
    expect(screen.getByText('col0,')).toBeTruthy();
  });

  it('is read only when its button is pressed, from the row of the Keys tab', async () => {
    const read = vi.fn().mockResolvedValue(change());
    const keys: KeyEntry[] = [
      makeKey('active_users', undefined, 'view changed outside varTrack', { state: 'unmanaged', reason: 'view changed outside varTrack', detail: 'definition', kind: 'view' }),
      makeKey('users.tmp', undefined, 'table added outside varTrack', { state: 'unmanaged', reason: 'table added outside varTrack' }),
    ];
    const api = { listKeys: vi.fn().mockResolvedValue(keys), definitionChange: read } as unknown as VarTrackApi;
    render(
      <ApiProvider api={api}>
        <KeysTab rule={rule()} env="live" onEnvChange={() => {}} filter="all" onFilterChange={() => {}} onSync={() => {}} />
      </ApiProvider>,
    );
    const button = await screen.findByRole('button', { name: 'Show the change' });
    expect(screen.getAllByRole('button', { name: 'Show the change' }).length).toBe(1);          // not on the table row
    expect(read).not.toHaveBeenCalled();
    fireEvent.click(button);
    expect(await screen.findByText('WHERE (users.id > 100);', { exact: false })).toBeTruthy();
    expect(read).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Hide the change' }));
    expect(screen.queryByText('WHERE (users.id > 100);', { exact: false })).toBeNull();
  });
});
