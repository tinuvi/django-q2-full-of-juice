# Broker

The broker sits between your Django instances and your Django Q2 cluster instances; accepting, saving and delivering task packages.

This fork supports a single broker: the Django ORM broker, which keeps the queue in a table of your database.
There is nothing to choose and nothing to install: with no broker setting at all, the queue lives in the `default` database.

!!! note "Looking for Redis, Amazon SQS, IronMQ or MongoDB?"
    Those brokers, and the `broker_class` setting for custom ones, were removed from this fork.
    Supporting one broker lets the cluster rely on what that broker guarantees, instead of on what every broker has in common.
    If you need one of them, use upstream [django-q2](https://github.com/django-q2/django-q2).
    See [orm](configure.md#orm_configuration) for what happens to a project that still configures them.

<a id="orm_broker"></a>
## Django ORM

* Queue stored in the database set by [orm](configure.md#orm_configuration), `default` unless you say otherwise
* [Transactional enqueue](#transactional-enqueue)
* [Delivery receipts](#delivery-receipts)
* Supports [bulk](configure.md#bulk) dequeue
* Needs Django's [Cache framework](https://docs.djangoproject.com/en/stable/topics/cache/#setting-up-the-cache) configured for [monitoring](monitor.md)
* Can be [configured](https://docs.djangoproject.com/en/stable/topics/cache/#database-caching) as its own cache backend
* Queue editable in [Django Admin](admin.md#queued-tasks)

Unless you have configured a dedicated database for it, this is not a broker for a very high message rate: every task is a row written, read and deleted.
For a medium message rate and scheduled tasks, it is the most convenient broker with guaranteed delivery.

### Transactional enqueue

A task is queued by inserting a row. When the code that calls `async_task` runs inside `transaction.atomic()` on the same database as the queue, that row is part of the transaction:

* if the transaction commits, the task becomes visible to the cluster at that moment, never before;
* if the transaction rolls back, the task was never queued.

```python
from django.db import transaction
from django_q.tasks import async_task

with transaction.atomic():
    order = Order.objects.create(...)
    # the worker can only pick this up once the order is committed
    async_task('orders.tasks.send_confirmation', order.pk)
```

This only holds when both use the same database.

!!! warning "Transactions on another database"
    Do not call `async_task` while a transaction is open on a database other than the one of the queue.
    Before it queues a task outside a transaction, the broker closes the connections Django considers obsolete, and a connection in the middle of a transaction on another database is one of them: that transaction is discarded without an error.
    This is a known limitation. It does not affect a transaction on the database of the queue itself.

### Delivery receipts

The cluster does not remove a task from the queue when it takes it. It locks it for [retry](configure.md#retry) seconds and removes it only after a worker has processed the task and the monitor has handled its result.
If that receipt does not arrive in time, because the cluster crashed, was killed or the task took too long, the task is presented again.

A task that fails is not acknowledged either, unless [ack_failures](configure.md#ack_failures) is set, so it is presented again after [retry](configure.md#retry) seconds. [max_attempts](configure.md#max_attempts) limits how many times that happens.

Some pointers:

* Don't set the [retry](configure.md#retry) timer to a lower or equal number than the task timeout.
* Retry time includes time the task spends waiting in the clusters internal queue.
* Don't set the [queue_limit](configure.md#queue_limit) so high that tasks time out while waiting to be processed.
* In case a task is worked on twice, the task result will be updated with the latest results.
* If a task runs twice and a previous run has succeeded, the new result will be discarded.
* Delivery is at least once: write tasks that can safely run again.

## Reference

The `Broker` class is what the cluster uses to talk to the queue. `django_q.brokers.orm.ORM` is its only implementation.
It is not an extension point: there is no setting to plug in another one.

### Broker

**Methods**

| Method | Description |
|---|---|
| `enqueue(task)` | Sends a task package to the queue and returns its tracking id. |
| `dequeue()` | Gets packages from the queue and returns a list of tuples with a tracking id and the package. |
| `acknowledge(id)` | Tells the broker that the task has been processed, which removes it from the queue. |
| `fail(id)` | Tells the broker that the message failed to be processed by the cluster. Currently only occurs when a cluster fails to unpack a task package. |
| `delete(id)` | Instructs the broker to delete this message from the queue. |
| `purge_queue()` | Empties the current queue of all messages. |
| `delete_queue()` | Deletes the current queue from the broker. |
| `queue_size()` | Returns the amount of messages in the queue that are ready to be taken. |
| `lock_size()` | Returns the number of messages currently awaiting acknowledgement. |
| `ping()` | Always returns True: the queue has no connection of its own to check. |
| `info()` | Shows the name of the broker and the database it uses. |

### brokers.get_broker()

```python
brokers.get_broker()
```

Returns the `Broker` instance of the current configuration.
