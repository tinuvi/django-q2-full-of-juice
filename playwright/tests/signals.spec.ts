import { expect, test } from '@playwright/test';

import {
  enqueue,
  getSignalCounts,
  resetSignalCounts,
  waitForTask,
  waitUntil,
} from '../helpers/api';

test.describe('django-q2 lifecycle signals', () => {
  test('pre_enqueue, post_enqueue, pre_execute, and post_execute all fire per task', async ({
    request,
  }) => {
    // Counts are tracked as sets of task ids in the file cache, so duplicate
    // enqueues never double-count the same id. We use a delta baseline rather
    // than asserting the post-reset state is exactly zero: when this spec
    // runs in parallel with others, a foreign signal can fire between the
    // reset and the baseline read, leaving the baseline non-zero.
    const initial = await resetSignalCounts(request);

    // Enqueue three tasks one at a time, waiting for each to finish before
    // the next. The recorder keeps one set of task ids per signal and updates
    // it with a read-modify-write: two workers recording `pre_execute` at the
    // same moment would lose one of the ids.
    const payloads = [
      { task: 'add', args: [1, 1] },
      { task: 'noop', args: ['sig'] },
      { task: 'concat', args: ['a', 'b'] },
    ];

    for (const payload of payloads) {
      const enqueued = await enqueue(request, payload);
      const done = await waitForTask(request, enqueued.task_id, { timeoutMs: 30_000 });
      expect(done.success).toBe(true);
    }

    const counts = await waitUntil(
      () => getSignalCounts(request),
      state =>
        state.pre_enqueue - initial.pre_enqueue >= 3 &&
        state.post_enqueue - initial.post_enqueue >= 3 &&
        state.pre_execute - initial.pre_execute >= 3 &&
        state.post_execute - initial.post_execute >= 3,
      {
        description: 'all four signal counters to advance by >= 3',
        timeoutMs: 20_000,
      },
    );

    expect(counts.pre_enqueue - initial.pre_enqueue).toBeGreaterThanOrEqual(3);
    // post_enqueue is paired with pre_enqueue and fires in the web process
    // too: the sample project only counts the ones that carry no failure.
    expect(counts.post_enqueue - initial.post_enqueue).toBeGreaterThanOrEqual(3);
    expect(counts.pre_execute - initial.pre_execute).toBeGreaterThanOrEqual(3);
    expect(counts.post_execute - initial.post_execute).toBeGreaterThanOrEqual(3);
  });
});
