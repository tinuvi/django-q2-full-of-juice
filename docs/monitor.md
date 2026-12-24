# Monitor

Each cluster saves its status in Django's [cache](configure.md#cache) in every [guard cycle](configure.md#guard_cycle). Read it with the `Stat` class, from any process that shares that cache with the cluster.
The local memory backend does not work, because each process has its own.

<a id="status"></a>
## Status

```python
from django_q.status import Stat

for stat in Stat.get_all():
    print(stat.cluster_name, stat.host, stat.status)

# or if you know the cluster
stat = Stat.get(pid=pid, cluster_id=cluster_id)
print(stat.status, stat.workers)
```

It also works from a shell, without a terminal, such as inside a container:

```bash
python manage.py shell -c "
from django_q.status import Stat
for stat in Stat.get_all():
    print({**vars(stat), 'uptime': stat.uptime()})
"
```

The status of a cluster that is gone stays in the cache for 10 seconds plus two [guard cycles](configure.md#guard_cycle), 11 seconds by default.

For a liveness probe use a [heartbeat file](cluster.md#health_checks) instead, which can be read without loading Django.

## What to look at

- A `task_q_size` that keeps rising means that you are taking on more tasks than your cluster can handle. It stops at the [queue_limit](configure.md#queue_limit). If it is always there and there are resources left, it may be time to add another cluster.
- `done_q_size` normally takes slightly longer to clear than the task queue, since the results are saved by a single process that has to access the database.
- An unusually high number of `reincarnations` means many recycles, timeouts or sudden deaths. Check your logs: the line of each sudden death carries the exit code of the process and the signal that killed it.

## Reference

### Stat

Cluster status object.

**Attributes**

| Attribute | Description |
|---|---|
| `cluster_id` | Id of this cluster, a UUID. |
| `cluster_name` | The name of this cluster, which is also the name of the [queue](cluster.md#multiple-queues) it works on. `None` when there is no saved status for the cluster, or when 0.6.0 or earlier saved it. |
| `host` | The hostname of the server this cluster is running on. |
| `pid` | The pid of the parent of the sentinel: the process that started the cluster, or the fork server when the [start_method](configure.md#start_method) is `forkserver`. |
| `tob` | Time Of Birth |
| `timestamp` | When this status was saved. |
| `reincarnations` | The number of times the sentinel had to start a new process, after a recycle, a sudden death or a timeout. |
| `status` | String representing the current [cluster status](#cluster-status). |
| `task_q_size` | The number of tasks currently in the task queue. [^f1] |
| `done_q_size` | The number of tasks currently in the result queue. [^f1] |
| `pusher` | The pid of the pusher process |
| `monitor` | The pid of the monitor process |
| `sentinel` | The pid of the sentinel process |
| `workers` | A list of process ids of the workers currently in the cluster pool. |

**Methods**

| Method | Description |
|---|---|
| `uptime()` | The number of seconds passed since the time of birth |
| `empty_queues()` | Returns true or false depending on any tasks still present in the task or result queue. |

**Class methods**

| Method | Description |
|---|---|
| `get(pid, cluster_id, broker=None)` | Gets the `Stat` of a cluster. For one that is not running it returns an object without the methods above, with the `Stopped` status and the `pid` you give. Takes an optional broker connection. |
| `get_all(broker=None)` | Returns a list of `Stat` objects for all active clusters. Takes an optional broker connection. |

### Cluster status

- **Starting** The cluster is spawning workers and getting ready.
- **Idle** Nothing is waiting in the queues. The workers can still be busy with a task.
- **Working** There are tasks or results waiting in the queues.
- **Stopping** The cluster does not take on any new tasks and is finishing.
- **Stopped** All tasks have been processed and the cluster is shutting down.

[^f1]: Uses `multiprocessing.Queue.qsize()` which is not implemented on OS X and always returns 0.
