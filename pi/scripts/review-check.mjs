// Run with: node scripts/review-check.mjs
import assert from "node:assert/strict";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createJiti } from "jiti";

const here = dirname(fileURLToPath(import.meta.url));
const jiti = createJiti(import.meta.url, { interopDefault: true });
const reviewModule = await jiti.import(join(here, "../extensions/review.ts"));

assert.equal(typeof reviewModule.classifyReviewOutcome, "function", "classifyReviewOutcome must be exported");
assert.equal(typeof reviewModule.buildReviewRubric, "function", "buildReviewRubric must be exported");

const { classifyReviewOutcome, buildReviewRubric } = reviewModule;

// Invalid or incomplete reports must never be treated as passed.
assert.equal(classifyReviewOutcome(""), "invalid");
assert.equal(classifyReviewOutcome("   \n  "), "invalid");
assert.equal(classifyReviewOutcome("无法读取仓库，未完成审查。"), "invalid");
assert.equal(classifyReviewOutcome("Overall Verdict: \"correct\" or \"needs attention\""), "invalid");
assert.equal(classifyReviewOutcome("Overall Verdict: not yet correct"), "invalid");
assert.equal(
	classifyReviewOutcome("Overall Verdict: Please correct the null dereference in foo.ts:12 before merging."),
	"invalid",
);
assert.equal(
	classifyReviewOutcome("Overall Verdict: Fails to return the correct exit code when input is empty."),
	"invalid",
);
assert.equal(
	classifyReviewOutcome(
		"## Verdict\nThe SQL filter drops rows when user_id is null; fix the query so counts stay correct.",
	),
	"invalid",
);
assert.equal(classifyReviewOutcome("## Verdict\n\n## Human Reviewer Callouts (Non-Blocking)\n- (none)"), "invalid");
assert.equal(classifyReviewOutcome("- [P3] Minor nit in foo.ts:10"), "invalid");

// Contradictory verdicts or findings must stop the loop as invalid.
assert.equal(
	classifyReviewOutcome("- [P3] Minor style note\n\n## Verdict\n- needs attention"),
	"invalid",
);
assert.equal(
	classifyReviewOutcome("- [P1] Null dereference in foo.ts:12\n\nOverall Verdict: correct"),
	"invalid",
);
assert.equal(
	classifyReviewOutcome("Overall Verdict: correct\nOverall Verdict: needs attention"),
	"invalid",
);
assert.equal(
	classifyReviewOutcome("Overall Verdict: unknown\nOverall Verdict: correct"),
	"invalid",
);
assert.equal(
	classifyReviewOutcome("## Verdict\n- correct\n- needs attention"),
	"invalid",
);

// Valid passing reviews.
assert.equal(classifyReviewOutcome("Overall Verdict: correct"), "passed");
assert.equal(classifyReviewOutcome("**Overall Verdict:** **correct**."), "passed");
assert.equal(classifyReviewOutcome("## Verdict\n- correct\n\n## Human Reviewer Callouts (Non-Blocking)\n- (none)"), "passed");
assert.equal(
	classifyReviewOutcome("## Findings\n- [P3] [代码定位] Tiny cleanup in foo.ts:8\n\n## Verdict\n- correct"),
	"passed",
);

// Valid blocking reviews.
assert.equal(
	classifyReviewOutcome("## Findings\n- [P1] [已运行证实] Crash on empty input in foo.ts:4\n\nOverall Verdict: needs attention"),
	"blocking",
);
assert.equal(
	classifyReviewOutcome(
		"## Findings\n- [P1] [代码定位] Crash in foo.ts:12\n\n## Verdict\nneeds attention\n\nCorrect behavior requires rejecting empty input.\n\n## Human Reviewer Callouts (Non-Blocking)\n- (none)",
	),
	"blocking",
);
assert.equal(
	classifyReviewOutcome("## Findings\n- [P2] Missing error check in foo.ts:20"),
	"blocking",
);
assert.equal(
	classifyReviewOutcome("Found an issue in prose.\n\n## Overall Verdict\nneeds attention"),
	"blocking",
);

// Code fences inside findings must not trigger false matches.
assert.equal(
	classifyReviewOutcome("```md\n- [P0] Example only\nOverall Verdict: needs attention\n```\n\nOverall Verdict: correct"),
	"passed",
);
assert.equal(
	classifyReviewOutcome(
		"## Findings\n- [P1] [代码定位] Reject contradictory example in parser.ts:12\n~~~text\nOverall Verdict: correct\n~~~\n\nOverall Verdict: needs attention",
	),
	"blocking",
);
assert.equal(
	classifyReviewOutcome(
		"## Findings\n- [P1] [代码定位] Nested fence example in doc.md:8\n````md\n```ts\nconst ok = true;\n```\nOverall Verdict: correct\n````\n\nOverall Verdict: needs attention",
	),
	"blocking",
);
assert.equal(
	classifyReviewOutcome(
		"## Findings\n1. [P3] [代码定位] Minor cleanup in a.py:3\n```python\n# helper comment\nx = 1\n```\n2. [P1] [已运行证实] Crash on empty payload in b.py:20\n\nOverall Verdict: needs attention",
	),
	"blocking",
);
assert.equal(
	classifyReviewOutcome(
		"~~~md\n## Findings\n- [P1] Fake finding inside example\n~~~\n\n## Findings\n- [P3] [代码定位] Minor note in a.ts:2\n\nOverall Verdict: correct",
	),
	"passed",
);

// Diff vs folder snapshot rubric scope must not contradict.
const diffRubric = buildReviewRubric({ type: "uncommitted" });
assert.match(diffRubric, /本次被 review 的变更中引入/);
assert.match(diffRubric, /与实际 diff 重叠/);
assert.match(diffRubric, /已运行证实/);
assert.match(diffRubric, /未验证推测/);

const folderRubric = buildReviewRubric({ type: "folder", paths: ["src"] });
assert.match(folderRubric, /snapshot/);
assert.doesNotMatch(folderRubric, /本次被 review 的变更中引入/);
assert.doesNotMatch(folderRubric, /与实际 diff 重叠/);
assert.match(folderRubric, /已运行证实/);

console.log("PASS: review outcome classification and target-aware rubric checks succeeded.");
