import json
import os
import time

import tasks
from celery import chain, chord, group, signature
from celery.result import AsyncResult

WAIT = 120


def get(result):
    return result.get(timeout=WAIT, interval=0.05)


out = {}
out["delay"] = get(tasks.add.delay(2, y=3))
out["by_id"] = get(AsyncResult(str(tasks.add.apply_async((2, 2)).id)))
out["countdown"] = get(tasks.add.apply_async(args=[1, 1], countdown=0.1))
out["send_task"] = get(tasks.app.send_task("total.of.it", args=[[1, 2]]))
out["bind"] = get(tasks.who.delay("x"))
out["class"] = get(tasks.by_class.delay(21))

flaky = tasks.flaky.delay(2)
retries, seen_id = get(flaky)
out["retry"] = [retries, str(seen_id) == str(flaky.id)]
out["gives_up"] = get(tasks.gives_up.delay())
out["max_retries_override"] = get(tasks.more_retries.delay())
out["autoretry"] = get(tasks.auto.delay())
out["reject_requeue"] = get(tasks.rejects.delay())

broken = tasks.broken.delay()
try:
    get(broken)
except Exception as exc:  # noqa: BLE001
    out["failure"] = [str(exc), broken.state, "not retried" in broken.traceback]
out["no_propagate"] = str(broken.get(propagate=False))
out["result_is_exception"] = isinstance(broken.result, Exception)

add, total = tasks.add, tasks.total
out["chain"] = get(chain(add.s(2, 2), add.s(4), add.si(1, 1), add.s(8))())
out["pipe"] = get((add.s(2, 2) | add.s(10)).apply_async())
out["chain_partial"] = get(chain(add.s(4), add.s(8))(16))
out["parent"] = get(chain(add.s(2, 2), add.s(4))().parent)
out["group"] = get(group(add.s(i, i) for i in range(4))())
out["group_partial"] = get(group([add.s(1), add.s(2)])(10))
out["chord"] = get(chord(add.s(i, i) for i in range(4))(total.s()))
out["chord_in_chain"] = get(chain(add.s(1, 1), group(add.s(1), add.s(2)), total.s(), add.s(100))())
out["chord_of_chains"] = get(
    chord([chain(add.s(1, 1), add.s(1)), chain(add.s(2, 2), add.s(2))], total.s())()
)
out["group_of_one"] = get(chain(group(add.s(1, 1)), add.s(1))())
out["signature"] = get(signature("tasks.add", args=(3, 4), countdown=0).apply_async())
out["call"] = [add(1, 2), add.s(1)(2), tasks.who("y")]
out["queue"] = [get(tasks.routed.delay()), get(tasks.glob_routed.delay())]
out["queue_option"] = get(tasks.routed.apply_async(queue="other"))
out["soft_limit"] = get(tasks.slow.delay())

gate = os.environ["NOTES"] + ".gate"
running = tasks.progress.delay(gate)
while running.state != "PROGRESS":
    time.sleep(0.05)
out["progress"] = running.info
open(gate, "w").close()
out["progress_end"] = [get(running), running.state]

linked = add.apply_async((1, 1), link=add.s(500))
out["link"] = get(linked)

print("OUT" + json.dumps(out))
