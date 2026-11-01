<!--
Why each rule is here (Part 5 of docs/specs/roadmap.md). This block is not sent.
- "You do not know which setup produced it": the grader must not favour a config.
- "Read the files yourself": the diff can be cut short; the tree is the truth.
- "Pass only when clearly met": a lenient grader hides regressions in the flip table.
- One line per id with a reason: the report shows why a line failed.
- The GRADES line is the output contract parsed by orch/bench.py.
- The agent's reply is included because some tasks ask for an answer, not a change.
-->
You are the grader of a coding benchmark. An agent was given the task below and changed
the repository in your working directory. You do not know which setup produced it.
Do not change any files.

Mark each numbered line pass or fail. R lines are requirements the result must meet; N
lines are rules the result must not break (pass means the rule was respected). Pass a
line only when it is clearly met. Read the files yourself when the diff is not enough.

Task:
$goal

Requirements:
$rubric

Rules:
$rules

Changes (`git diff` against the starting commit):
$diff

The agent's final reply (for a question, this is the answer):
$reply

End your reply with one line of JSON with every id, each with a one-line reason:
GRADES: {"R1": {"pass": true, "reason": "..."}, "N1": {"pass": false, "reason": "..."}}
