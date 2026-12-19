// @vitest-environment jsdom
/**
 * Compare with…: two environments of a database rule, side by side. It lists what one database holds that the other does
 * not, says when they are the same, and asks for nothing until two different environments are chosen.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiProvider, type VarTrackApi } from '../../api';
import type { EnvironmentComparison, RuleView } from '../../api/types';
import { makeRule, makeSync, makeTarget } from '../../test/builders';
import { CompareTab } from './CompareTab';

afterEach(cleanup);

const rule = (...envs: string[]): RuleView =>
  makeRule({ name: 'gitea/sql', tenant: 'acme', sinkType: 'sql', targets: envs.map(env => makeTarget({ env, lastSync: makeSync() })) });

function page(view: RuleView, compareEnvironments: VarTrackApi['compareEnvironments']) {
  const api = { compareEnvironments } as unknown as VarTrackApi;
  return render(
    <ApiProvider api={api}>
      <CompareTab rule={view} />
    </ApiProvider>,
  );
}

const answer = (more: Partial<EnvironmentComparison>): EnvironmentComparison => ({
  a: 'staging', b: 'production', same: false, count: 0, objects: [3, 2], differences: [], ...more,
});

describe('Compare with…', () => {
  it('reads the two databases and lists each difference in the drift report\'s words', async () => {
    const read = vi.fn().mockResolvedValue(answer({
      count: 1,
      differences: [{ object: 'migration 0042_add_phone', state: 'only_a', message: 'migration 0042_add_phone is in staging and not in production' }],
    }));
    page(rule('staging', 'production'), read);

    expect(await screen.findByText('migration 0042_add_phone is in staging and not in production')).toBeTruthy();
    expect(read).toHaveBeenCalledWith('gitea/sql', 'staging', 'production', 'acme');
  });

  it('says so when the two databases hold the same', async () => {
    page(rule('staging', 'production'), vi.fn().mockResolvedValue(answer({ same: true, objects: [3, 3] })));
    expect(await screen.findByText(/hold the same objects/)).toBeTruthy();
  });

  it('asks for nothing until two different environments are chosen', async () => {
    const read = vi.fn().mockResolvedValue(answer({ same: true }));
    page(rule('staging', 'production'), read);
    await screen.findByText(/hold the same objects/);
    read.mockClear();

    fireEvent.change(screen.getByLabelText('With'), { target: { value: 'staging' } });
    expect(await screen.findByText('Pick two environments')).toBeTruthy();
    expect(read).not.toHaveBeenCalled();
  });

  it('says there is nothing to compare with when only one environment has been written', () => {
    page(rule('staging'), vi.fn());
    expect(screen.getByText(/nothing to compare it with/)).toBeTruthy();
  });
});
