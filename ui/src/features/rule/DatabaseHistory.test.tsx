// @vitest-environment jsdom
/**
 * "In the database": the history table's rows with how each came to be. A values rule keeps no such table, and a database
 * that cannot be read says so.
 */
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiProvider, type VarTrackApi } from '../../api';
import type { DatabaseHistory as History, DatabaseHistoryRow } from '../../api/types';
import { makeRule } from '../../test/builders';
import { DatabaseHistory, keepsDatabaseHistory } from './DatabaseHistory';

afterEach(cleanup);

const row = (more: Partial<DatabaseHistoryRow>): DatabaseHistoryRow => ({
  id: '0001_init', kind: 'migration', label: '0001_init', how: 'ran', commit: '4f2a9c1b77aa0000', appliedAt: '2026-12-20T10:02:11Z',
  tookMs: 1240, file: 'db/postgres.yaml', sha256: 'ab12', ...more,
});

const history = (more: Partial<History>): History => ({ supported: true, rows: [], total: 0, shape: null, error: null, ...more });

function page(read: VarTrackApi['databaseHistory']) {
  const api = { databaseHistory: read } as unknown as VarTrackApi;
  const rule = makeRule({ name: 'gitea/sql-pg', tenant: 'acme', updateStrategy: 'STRATEGY_SCHEMA' });
  return render(<ApiProvider api={api}><DatabaseHistory rule={rule} env="taken" /></ApiProvider>);
}

describe('In the database', () => {
  it('lists each row with how it came to be, how long it took and the shape line', async () => {
    const read = vi.fn().mockResolvedValue(history({
      rows: [
        row({ id: '0002_add_phone', label: '0002_add_phone' }),
        row({ id: 'definition:active_users', kind: 'definition', label: 'view active_users', how: 'defined', tookMs: 0 }),
        row({ id: '0001_init', how: 'adopted', tookMs: 0 }),
        row({ id: '0003_x', label: '0003_x', how: 'found', tookMs: 0 }),
      ],
      total: 9, shape: { commit: '9999aaaabbbb', appliedAt: '2026-12-20T10:02:11Z' },
    }));
    page(read);
    expect(await screen.findByText('view active_users')).toBeTruthy();
    expect(read).toHaveBeenCalledWith('gitea/sql-pg', 'taken', 'acme');
    expect(['Ran', 'Made', 'Adopted', 'Found done'].every(w => screen.getAllByText(w).length === 1)).toBe(true);
    expect(screen.getByText('1.2 s')).toBeTruthy();
    expect(screen.getByText(/The newest 4 of 9 are listed/)).toBeTruthy();
    expect(screen.getByText('9999aaaa')).toBeTruthy();
  });

  it('shows a data migration with its matched and changed counts and a started one as a warning', async () => {
    page(vi.fn().mockResolvedValue(history({
      rows: [row({ id: '0001_fill', label: '0001_fill', kind: 'data migration', how: 'started', matched: null, modified: null, tookMs: 0 }),
             row({ id: '0000_x', label: '0000_x', kind: 'data migration', matched: 3, modified: 2 })],
      total: 2,
    })));
    expect(await screen.findByText('Started')).toBeTruthy();
    expect(screen.getByText('Matched · changed')).toBeTruthy();
    expect(screen.getByText('3 · 2')).toBeTruthy();
  });

  it('says so when nothing was run and when the database cannot be read', async () => {
    page(vi.fn().mockResolvedValue(history({})));
    expect(await screen.findByText(/holds no history yet/)).toBeTruthy();
    cleanup();
    page(vi.fn().mockResolvedValue(history({ error: "read the history of taken from MongoDB failed (error 3fa91c0d)" })));
    expect(await screen.findByText("read the history of taken from MongoDB failed (error 3fa91c0d)")).toBeTruthy();
  });

  it('shows nothing for a rule that keeps no history table', async () => {
    page(vi.fn().mockResolvedValue(history({ supported: false })));
    await screen.findByText('In the database');
    expect(screen.queryByText(/holds no history yet/)).toBeNull();
  });

  it('is shown for a database rule only', () => {
    expect(keepsDatabaseHistory(makeRule({ updateStrategy: 'STRATEGY_SCHEMA' }))).toBe(true);
    expect(keepsDatabaseHistory(makeRule({ updateStrategy: 'STRATEGY_KEY_VALUE' }))).toBe(false);
    expect(keepsDatabaseHistory(makeRule({}))).toBe(false);
  });
});
