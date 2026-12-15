import { describe, expect, it } from 'vitest';
import { SINK_ICON, SINK_LABEL } from '../components/Icon';

describe('the sinks the UI names', () => {
  it('has a label and an icon for every sink, and no two sinks share a label', () => {
    const kinds = Object.keys(SINK_LABEL);
    expect(Object.keys(SINK_ICON).sort()).toEqual([...kinds].sort());
    expect(new Set(Object.values(SINK_LABEL)).size).toBe(kinds.length);
    for (const kind of kinds) expect(SINK_LABEL[kind as keyof typeof SINK_LABEL].length).toBeGreaterThan(0);
  });

  it('calls the oci sink an OCI registry and draws it as a package', () => {
    expect(SINK_LABEL.oci).toBe('OCI registry');
    expect(SINK_ICON.oci).toBe('package');
  });
});
