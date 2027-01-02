- date: 2026-12-30
- test: `tests/test_cowork_routing.py::test_spawn_validation_timeout_is_not_retried`
- kind: test bug
- PR: #2609

The spawn's shortened route budget (0.2 s) was not reliably below the stalled validation's
deadline on the coarse Windows clock (2a02710c), so the spawn sometimes finished inside the budget and the
timeout assertion failed with no product change. 2a02710c cut the budget to 0.1 s. Review then
found the test could pass before validation began (r5117604608), so 3e1b9af9 sets a 1.0 s budget
that covers auth and worker startup, trickles each validate response for longer than that, and
asserts the one validation attempt began before the budget ran out. A deterministic clock would
remove the timing dependence and is left for a follow-up.
