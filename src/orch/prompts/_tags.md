<!--
Shared by the planner and the tagger, so the type and difficulty buckets are defined once.
- The anchors make difficulty comparable across runs; predictions are bucketed by it.
-->
- "type": one of code (new feature), fix (debugging or a bug fix), refactor, test, docs,
  config (build, CI, packaging), research (an answer, no file changes).
- "difficulty": easy (one file, an obvious change), medium (a few files or some design),
  hard (cross-cutting, or needs debugging).
