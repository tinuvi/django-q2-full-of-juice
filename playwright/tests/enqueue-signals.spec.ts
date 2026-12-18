import { expect, test } from '@playwright/test';

import {
  enqueue,
  enqueueChain,
  getEnqueueSignals,
  waitForGroupCount,
  waitForTask,
} from '../helpers/api';

// Runs in the `parallel` tier: it only reads the enqueue record of its own
// task ids, which no other spec writes (see PARALLELISM MODEL in
// playwright.config.ts).
const PAIR = [{ signal: 'pre_enqueue' }, { signal: 'post_enqueue', failed: false }];

test.describe('pre_enqueue / post_enqueue pair', () => {
  test('a task queued by the web process gets both signals, in order', async ({
    request,
  }) => {
    const enqueued = await enqueue(request, { task: 'add', args: [2, 3] });

    // Both signals are sent by the call to async_task that served the request,
    // so the record is complete once the response is back: nothing to wait for.
    const recorded = await getEnqueueSignals(request, enqueued.task_id);
    expect(recorded.events).toEqual(PAIR);

    const done = await waitForTask(request, enqueued.task_id, { timeoutMs: 30_000 });
    expect(done.success).toBe(true);
  });

  test('every link of a chain gets both signals, also the ones the monitor queues', async ({
    request,
  }) => {
    // The web process queues the first link only. Each next link is queued by
    // the monitor process, when it gets the result of the previous one.
    const enqueued = await enqueueChain(request, [
      { task: 'add', args: [1, 2] },
      { task: 'add', args: [10, 20] },
      { task: 'concat', args: ['a', 'b'] },
    ]);

    const group = await waitForGroupCount(request, enqueued.group_id, 3);
    expect(group.success_count).toBe(3);

    for (const task of group.tasks) {
      const recorded = await getEnqueueSignals(request, task.id as string);
      expect(recorded.events, `enqueue signals of ${task.id}`).toEqual(PAIR);
    }
  });
});
