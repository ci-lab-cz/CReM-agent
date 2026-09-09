Your provider context has reached its rollover threshold while an iteration is still
open. Do not start new work, generate candidates, or dock anything now.

Call `record_open_iteration_checkpoint` once for the open iteration, with `trigger`,
and a `state` object containing `current_strategy`, `next_step_priorities`, optional
`important_evidence`, and an `in_flight` object naming the exact operation or query you
were about to perform next. Everything reconstructible from the database is added
automatically; supply only what exists in this conversation.

Then end your turn immediately. A fresh session continues the same open iteration from
that checkpoint. If the checkpoint call fails, report the error and end the turn anyway:
your session keeps its authority and the run continues unchanged.
