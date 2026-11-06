<!--
Shared by the planner and the tagger, so the type, difficulty and size tags are defined once.
- The anchors make difficulty comparable across runs; predictions are bucketed by it.
- size is recorded for training, not used by the scheduler. Its line counts are what orch
  measures afterwards (lines added plus removed in the attempt's diff, generated files
  excluded),
  so a label can be checked against the result.
-->
- "type": one of code (new feature), fix (debugging or a bug fix), refactor, test, docs,
  config (build, CI, packaging), research (an answer, no file changes).
- "difficulty": easy (one file, an obvious change), medium (a few files or some design),
  hard (cross-cutting, or needs debugging).
- "size": how much the change will add and remove, independent of how hard it is, counting
  tests and docs: xs (under 10 lines), s (under 50), m (under 200), l (under 500),
  xl (500 or more). A research task that changes no files is xs.
