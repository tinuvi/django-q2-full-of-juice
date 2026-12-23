# Cluster

Django Q2 uses Python's multiprocessing module to manage a pool of workers that will handle your tasks.
Start your cluster using Django's `manage.py` command:

```bash
python manage.py qcluster
```

You should see the cluster starting

```text
10:57:40 [Q] INFO Q Cluster freddie-uncle-twenty-ten starting.
10:57:40 [Q] INFO Process-ede257774c4444c980ab479f10947acc ready for work at 31784
10:57:40 [Q] INFO Process-ed580482da3f42968230baa2e4253e42 ready for work at 31785
10:57:40 [Q] INFO Process-8a370dc2bc1d49aa9864e517c9895f74 ready for work at 31786
10:57:40 [Q] INFO Process-74912f9844264d1397c6e54476b530c0 ready for work at 31787
10:57:40 [Q] INFO Process-b00edb26c6074a6189e5696c60aeb35b ready for work at 31788
10:57:40 [Q] INFO Process-b0862965db04479f9784a26639ee51e0 ready for work at 31789
10:57:40 [Q] INFO Process-7e8abbb8ca2d4d9bb20a937dd5e2872b ready for work at 31790
10:57:40 [Q] INFO Process-b0862965db04479f9784a26639ee51e0 ready for work at 31791
10:57:40 [Q] INFO Process-67fa9461ac034736a766cd813f617e62 monitoring at 31792
10:57:40 [Q] INFO Process-eac052c646b2459797cee98bdb84c85d guarding cluster at 31783
10:57:40 [Q] INFO Process-5d98deb19b1e4b2da2ef1e5bd6824f75 pushing tasks at 31793
10:57:40 [Q] INFO Q Cluster freddie-uncle-twenty-ten running.
```

Stopping the cluster with ctrl-c or either the `SIGTERM` and `SIGKILL` signals, will initiate the [stop procedure](architecture.md#stop_procedure)

```text
16:44:12 [Q] INFO Q Cluster freddie-uncle-twenty-ten stopping.
16:44:12 [Q] INFO Process-eac052c646b2459797cee98bdb84c85d stopping cluster processes
16:44:13 [Q] INFO Process-5d98deb19b1e4b2da2ef1e5bd6824f75 stopped pushing tasks
16:44:13 [Q] INFO Process-b0862965db04479f9784a26639ee51e0 stopped doing work
16:44:13 [Q] INFO Process-7e8abbb8ca2d4d9bb20a937dd5e2872b stopped doing work
16:44:13 [Q] INFO Process-b0862965db04479f9784a26639ee51e0 stopped doing work
16:44:13 [Q] INFO Process-b00edb26c6074a6189e5696c60aeb35b stopped doing work
16:44:13 [Q] INFO Process-74912f9844264d1397c6e54476b530c0 stopped doing work
16:44:13 [Q] INFO Process-8a370dc2bc1d49aa9864e517c9895f74 stopped doing work
16:44:13 [Q] INFO Process-ed580482da3f42968230baa2e4253e42 stopped doing work
16:44:13 [Q] INFO Process-ede257774c4444c980ab479f10947acc stopped doing work
16:44:14 [Q] INFO Process-67fa9461ac034736a766cd813f617e62 stopped monitoring results
16:44:15 [Q] INFO Q Cluster freddie-uncle-twenty-ten has stopped.
```

The number of workers, optional timeouts, recycles and cpu_affinity can be controlled via the [configure](configure.md) settings.

Pass `--run-once` to have the cluster process the currently queued tasks and then stop. This is mainly useful for tests and one-off batch runs:

```bash
python manage.py qcluster --run-once
```

In a test, use a `TransactionTestCase`. The cluster is another process, which does not see what a `TestCase` keeps in its transaction. With the `fork` start method, that transaction is lost too.

## Multiple Clusters

You can have multiple clusters on multiple machines, working on the same queue as long as:

- They connect to the same [broker](brokers.md).
- They use the same cluster name. See [configure](configure.md)
- They share the same `SECRET_KEY` for Django.

<a id="multiple-queues"></a>
## Multiple Queues

You can have multiple queues in one Django site, and use multiple cluster to work on each queue.
Different queues are identified by different queue names which are also cluster names.
To run an alternate cluster, e.g. to work on the 'long' queue, start your cluster with command:

```bash
# On Linux
Q_CLUSTER_NAME=long python manage.py qcluster

# On Windows
python manage.py qcluster --name long
```

You can set different Q_CLUSTER options for alternative clusters, such as 'timeout', 'queue_limit'
and any other options which are valid in [configure](configure.md). See [alt-clusters](configure.md#alt-clusters).

!!! note
    To use multiple queue, use the keyword argument `cluster` in async_task() and schedule():

    * if `cluster` is not set (the default), async_task() and schedule() will be handled by the default cluster;
    * if `cluster` is set, only clusters with matching cluster name will run the task or do the schedule.

    `async_iter()` and each link of a [chain](chain.md) take it too. A link without it goes to the cluster that ran the link before.

!!! warning "Cached results of another cluster"
    With [`cached`](tasks.md#cached-operations), `result()` and the other functions only find what the default cluster ran, and the `result()` of a [`Chain`](chain.md#chain) without a `wait` never returns. Give the broker of the other cluster to the functions that end in `_cached`:

    ```python
    from django_q.brokers import get_broker
    from django_q.tasks import async_task, result_cached

    task_id = async_task('math.floor', 1.5, cluster='long', cached=60)
    result_cached(task_id, wait=500, broker=get_broker('long'))
    ```

## Using a Procfile

If you host on [Heroku](https://heroku.com) or you are using [Honcho](https://github.com/nickstenning/honcho) you can start the cluster from a `Procfile` with an entry like this:

```text
worker: python manage.py qcluster
```

## Process managers

While you certainly can run a Django Q2 with a process manager like [Supervisor](http://supervisord.org/) or [Circus](https://circus.readthedocs.org/en/latest/) it is not strictly necessary.
The cluster has an internal sentinel that checks the health of all the processes and recycles or reincarnates according to your settings or in case of unexpected crashes.
Because of the multiprocessing daemonic nature of the cluster, it is impossible for a process manager to determine the clusters health and resource usage.

There is one failure the sentinel can not recover from: a process killed while it holds the lock of an internal queue. See [abnormal deaths](architecture.md#abnormal_deaths).
The `qcluster` command exits with a non-zero code when the cluster can not start, e.g. because the broker can not be reached.
If a process manager or a container runtime restarts your cluster, enable [exit_on_abnormal_death](configure.md#exit_on_abnormal_death) so the cluster exits with a non-zero code in that case instead of staying up without processing tasks.

An example `circus.ini`

```ini
[circus]
check_delay = 5
endpoint = tcp://127.0.0.1:5555
pubsub_endpoint = tcp://127.0.0.1:5556
stats_endpoint = tcp://127.0.0.1:5557

[watcher:django_q]
cmd = python manage.py qcluster
numprocesses = 1
copy_env = True
```

Note that we only start one process. It is not a good idea to run multiple instances of the cluster in the same environment since this does nothing to increase performance and in all likelihood will diminish it.
Control your cluster using the `workers`, `recycle` and `timeout` settings in your [configure](configure.md)

An example `supervisor.conf`

```ini
[program:django-q]
command = python manage.py qcluster
stopasgroup = true
```

Supervisor's `stopasgroup` will ensure that the single process doesn't leave orphan process on stop or restart.

<a id="health_checks"></a>
## Health checks

Set [heartbeat_file](configure.md#heartbeat_file) to have the sentinel update the date of a file for as long as it is alive:

```python
Q_CLUSTER = {
    'name': 'myproject',
    'heartbeat_file': '/tmp/qcluster.heartbeat',
}
```

A probe then only needs a shell. This one succeeds when the file was updated within the last minute, and fails when it is older or does not exist:

```bash
test -n "$(find /tmp/qcluster.heartbeat -mmin -1)"
```

The file does not exist until the cluster is up, so the probe fails while it starts. Give it that time with a startup probe:

```yaml
# Kubernetes
startupProbe:
  exec:
    command: ["sh", "-c", 'test -n "$(find /tmp/qcluster.heartbeat -mmin -1)"']
  periodSeconds: 5
  failureThreshold: 24
livenessProbe:
  exec:
    command: ["sh", "-c", 'test -n "$(find /tmp/qcluster.heartbeat -mmin -1)"']
  periodSeconds: 30
```

or, in a `Dockerfile`, with a start period:

```dockerfile
HEALTHCHECK --start-period=2m CMD test -n "$(find /tmp/qcluster.heartbeat -mmin -1)"
```

If the file outlives a restart of the container, as in an `emptyDir` volume, the one of the previous run is there until the cluster has loaded Django and removes it. Delete it before you start the cluster, so that no probe sees it:

```bash
rm -f /tmp/qcluster.heartbeat && exec python manage.py qcluster
```

!!! note
    Do not make the probe much stricter than a minute, and keep it well above [guard_cycle](configure.md#guard_cycle). The sentinel also runs the scheduler and replaces workers between two updates, which a slow database can hold for some seconds.

The file tells that the sentinel is alive, not that tasks are being processed. Enable [exit_on_abnormal_death](configure.md#exit_on_abnormal_death) for the failure the sentinel can not recover from.

## Reference

### Cluster

**Methods**

| Method | Description |
|---|---|
| `start` | Spawns a cluster and then returns |
| `stop` | Initiates [stop procedure](architecture.md#stop_procedure) and waits for it to finish. |
| `stat` | returns a `Stat` object with the current cluster status. |
| `wait` | Blocks until the [sentinel](architecture.md#sentinel) exits and returns the exit code the hosting process should end with: `0` after a requested stop, otherwise the exit code of the sentinel (`128` plus the signal number when a signal killed it). |

**Attributes**

| Attribute | Description |
|---|---|
| `pid` | The cluster process id. |
| `host` | The current hostname |
| `sentinel` | returns the `multiprocessing.Process` containing the [sentinel](architecture.md#sentinel). |
| `timeout` | The clusters timeout setting in seconds |
| `start_event` | A `multiprocessing.Event` indicating if the [sentinel](architecture.md#sentinel) has finished starting the cluster |
| `stop_event` | A `multiprocessing.Event` used to instruct the [sentinel](architecture.md#sentinel) to initiate the [stop procedure](architecture.md#stop_procedure) |
| `is_starting` | Bool. Indicating that the cluster is busy starting up |
| `is_running` | Bool. Tells you if the cluster is up and running. |
| `is_stopping` | Bool. Shows that the stop procedure has been started. |
| `has_stopped` | Bool. Tells you if the cluster has finished the stop procedure |
