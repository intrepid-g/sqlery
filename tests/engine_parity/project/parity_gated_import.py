"""A task module whose import blocks: the job is claimed and its child is alive, but the user's
function has not started."""

import parity_tasks

parity_tasks.emit("importing")
parity_tasks.gate("import")


def run(tag="gated_import"):
    parity_tasks.emit("start", tag=tag)
    return "imported"
