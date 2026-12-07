// Run with: node scripts/lifecycle-check.mjs
import assert from "node:assert/strict";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createJiti } from "jiti";

const here = dirname(fileURLToPath(import.meta.url));
const jiti = createJiti(import.meta.url, { interopDefault: true });
const lifecycle = await jiti.import(join(here, "../extensions/orchestration/lifecycle.ts"));

const { ProcessSnapshotError, ProcessTracker, snapshotWithRetry } = lifecycle;

assert.equal(typeof snapshotWithRetry, "function");

const root = {
	pid: 42424,
	ppid: 1,
	pgid: 42424,
	state: "S",
	started: "Mon Dec  7 12:00:00 2026",
};

// 1. Transient ps failure recovers on retry during refresh().
{
	let calls = 0;
	const tracker = new ProcessTracker(
		root,
		async () => {
			calls += 1;
			if (calls <= 2) throw new Error("transient ps failure");
			return [root];
		},
		() => {},
		async () => [],
		3,
		1,
	);
	const live = await tracker.refresh();
	assert.equal(calls, 3, "refresh should retry transient ps failures");
	assert.equal(live.length, 1);
	assert.equal(live[0].pid, root.pid);
}

// 2. Persistent ps failure during stop() MUST throw and never falsely confirm stop.
{
	let calls = 0;
	const tracker = new ProcessTracker(
		root,
		async () => {
			calls += 1;
			throw new Error("persistent ps failure");
		},
		() => {},
		async () => [],
		3,
		1,
	);
	await assert.rejects(() => tracker.stop(), /persistent ps failure/);
	assert.equal(calls, 3, "stop should retry bounded attempts then fail conservatively");
	await assert.rejects(
		() => tracker.refresh(),
		(err) => err instanceof ProcessSnapshotError && /persistent ps failure/.test(err.message),
		"persistent snapshot failures must surface as ProcessSnapshotError",
	);
}

// 2b. Ownership mismatch is NOT a ProcessSnapshotError so polling never swallows it.
{
	const reusedLeader = { ...root, started: "Mon Dec  7 12:05:00 2026" };
	const tracker = new ProcessTracker(
		root,
		async () => [reusedLeader],
		() => {},
		async () => [],
		1,
		0,
	);
	await assert.rejects(
		() => tracker.refresh(),
		(err) => !(err instanceof ProcessSnapshotError) && /ownership cannot be confirmed/.test(err.message),
		"ownership errors must not be classified as transient ProcessSnapshotError",
	);
}

// 3. Stop succeeds cleanly after transient ps failure recovers and process exits.
{
	let calls = 0;
	const signals = [];
	const tracker = new ProcessTracker(
		root,
		async () => {
			calls += 1;
			if (calls === 1) throw new Error("transient ps failure during stop");
			if (calls === 2) return [root];
			if (calls === 3) return [root];
			return [];
		},
		(pid, signal) => {
			signals.push([pid, signal]);
		},
		async () => [],
		3,
		1,
	);
	await tracker.stop();
	assert.deepEqual(signals, [
		[root.pid, "SIGSTOP"],
		[root.pid, "SIGKILL"],
	]);
}

console.log("PASS: lifecycle ps retry, ownership separation, and conservative stop failure checks succeeded.");
