// Run with: node scripts/subagent-model-check.mjs
// End-to-end check for subagent model resolution and virtual-model preflight across
// tool execute, SUBAGENT_SERVICE_CHANNEL invocations, and SubagentContinuation.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, mkdir, readdir, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createJiti } from "jiti";

const here = dirname(fileURLToPath(import.meta.url));
const root = await mkdtemp(join(tmpdir(), "subagent-model-check-"));
const projectDir = await realpath(await mkdir(join(root, "project"), { recursive: true }).then(() => join(root, "project")));
const agentDir = join(root, "agent");
await mkdir(agentDir, { recursive: true });

// Isolate agent dir and clear child-mode env vars before importing subagent.ts.
const savedEnv = {
	PI_CODING_AGENT_DIR: process.env.PI_CODING_AGENT_DIR,
	PI_TMUX_SUBAGENT_CHILD: process.env.PI_TMUX_SUBAGENT_CHILD,
	PI_TMUX_SUBAGENT_RESULT: process.env.PI_TMUX_SUBAGENT_RESULT,
	PI_TMUX_SUBAGENT_SPEC: process.env.PI_TMUX_SUBAGENT_SPEC,
	PI_MONTE_ORCHESTRATION_CHILD: process.env.PI_MONTE_ORCHESTRATION_CHILD,
};
process.env.PI_CODING_AGENT_DIR = agentDir;
delete process.env.PI_TMUX_SUBAGENT_CHILD;
delete process.env.PI_TMUX_SUBAGENT_RESULT;
delete process.env.PI_TMUX_SUBAGENT_SPEC;
delete process.env.PI_MONTE_ORCHESTRATION_CHILD;

const TMUX_STOP_MARKER = "TEST_STOP_BEFORE_TMUX";

const CATALOG = [
	{ provider: "antigravity", id: "claude-opus-5-5", api: "pi-virtual" },
	{ provider: "antigravity", id: "gemini-4-neon", api: "pi-virtual" },
	{ provider: "sub2api", id: "gpt-6-astra", api: "openai-responses" },
	{ provider: "sub2api", id: "gpt-6.1-sol", api: "openai-responses" },
	{ provider: "4router", id: "claude-opus-5-5", api: "anthropic-messages" },
	{ provider: "openrouter", id: "openai/gpt-5", api: "openai-completions" },
	{ provider: "openrouter", id: "openai/gpt-6", api: "openai-completions" },
	{ provider: "openrouter", id: "anthropic/claude-sonnet", api: "openai-completions" },
	{ provider: "openrouter", id: "openrouter/free", api: "openai-completions" },
	{ provider: "openai", id: "gpt-6", api: "openai-responses" },
	{ provider: "corp/gw", id: "org/custom-v1", api: "openai-completions" },
	{ provider: "corp", id: "plain-v1", api: "openai-completions" },
];

function createModelRegistry(models = CATALOG) {
	return {
		getAll: () => models,
		find: (provider, id) => models.find((m) => m.provider === provider && m.id === id),
		hasConfiguredAuth: () => true,
	};
}

function createCtx(activeModel, sessionId, models = CATALOG) {
	return {
		cwd: projectDir,
		model: activeModel,
		modelRegistry: createModelRegistry(models),
		isProjectTrusted: () => true,
		sessionManager: {
			getSessionId: () => sessionId,
		},
		ui: {
			notify: () => {},
			setStatus: () => {},
		},
	};
}

try {
	const jiti = createJiti(import.meta.url);
	const { SUBAGENT_SERVICE_CHANNEL } = await jiti.import(join(here, "../extensions/orchestration/protocol.ts"));
	const { default: subagentExtension } = await jiti.import(join(here, "../extensions/subagent.ts"));

	const tools = new Map();
	const eventHandlers = new Map();
	const execCalls = [];

	const fakePi = {
		registerFlag: () => {},
		getFlag: () => undefined,
		registerTool: (tool) => tools.set(tool.name, tool),
		registerCommand: () => {},
		on: () => {},
		getThinkingLevel: () => "medium",
		events: {
			on: (channel, handler) => eventHandlers.set(channel, handler),
			emit: (channel, payload) => eventHandlers.get(channel)?.(payload),
		},
		exec: async (cmd, args) => {
			execCalls.push([cmd, args]);
			if (cmd === "tmux" && args.length === 1 && args[0] === "-V") {
				return { code: 1, stdout: "", stderr: TMUX_STOP_MARKER, killed: false };
			}
			throw new Error(`Unexpected pi.exec call in test: ${cmd} ${args.join(" ")}`);
		},
	};

	subagentExtension(fakePi);
	const subagentTool = tools.get("subagent");
	const serviceHandler = eventHandlers.get(SUBAGENT_SERVICE_CHANNEL);
	assert.ok(subagentTool, "subagent tool must be registered");
	assert.ok(serviceHandler, "SUBAGENT_SERVICE_CHANNEL handler must be registered");

	async function runToolExpectResolved(activeModel, params, expected, models = CATALOG) {
		const sessionId = randomUUID();
		const parentDir = join(agentDir, "tmux-subagents", sessionId);
		const ctx = createCtx(activeModel, sessionId, models);
		execCalls.length = 0;
		await assert.rejects(
			() => subagentTool.execute("tc-1", { task: "smoke task", ...params }, undefined, undefined, ctx),
			new RegExp(TMUX_STOP_MARKER),
		);
		assert.deepEqual(execCalls, [["tmux", ["-V"]]], "Must stop cleanly at tmux -V probe");
		const runs = await readdir(parentDir);
		assert.equal(runs.length, 1, "Expected exactly one run directory");
		const runDir = join(parentDir, runs[0]);
		const spec = JSON.parse(await readFile(join(runDir, "spec.json"), "utf8"));
		const launch = await readFile(join(runDir, "launch.sh"), "utf8");
		assert.equal(spec.provider, expected.provider, `spec.provider mismatch for ${JSON.stringify(params)}`);
		assert.equal(spec.model, expected.model, `spec.model mismatch for ${JSON.stringify(params)}`);
		assert.ok(
			launch.includes(`'--provider' '${expected.provider}' '--model' '${expected.model}'`),
			`launch.sh missing expected --provider/--model: ${launch}`,
		);
		return { spec, launch };
	}

	async function runToolExpectRejected(activeModel, params, errorPattern, models = CATALOG) {
		const sessionId = randomUUID();
		const parentDir = join(agentDir, "tmux-subagents", sessionId);
		const ctx = createCtx(activeModel, sessionId, models);
		execCalls.length = 0;
		await assert.rejects(
			() => subagentTool.execute("tc-1", { task: "smoke task", ...params }, undefined, undefined, ctx),
			errorPattern,
		);
		assert.equal(execCalls.length, 0, "Rejected call must not invoke pi.exec");
		const entries = await readdir(parentDir).catch(() => []);
		assert.equal(entries.length, 0, "Rejected call must not create any run directory");
	}

	async function runService(invocation, ctx) {
		return new Promise((resolve, reject) => {
			serviceHandler({
				kind: "run",
				requestId: randomUUID(),
				invocation,
				ctx,
				resolve,
				reject,
			});
		});
	}

	const agyOpus = CATALOG[0];
	const agyGemini = CATALOG[1];
	const routerClaude = CATALOG[4];
	const orGpt5 = CATALOG[5];

	// 1. Primary bug fix: parent on antigravity, tool called with model="sub2api/gpt-6-astra" only.
	await runToolExpectResolved(agyOpus, { model: "sub2api/gpt-6-astra" }, { provider: "sub2api", model: "gpt-6-astra" });

	// 2. Explicit provider + model separately.
	await runToolExpectResolved(agyOpus, { provider: "sub2api", model: "gpt-6-astra" }, { provider: "sub2api", model: "gpt-6-astra" });

	// 3. Redundant matching prefix stripped once.
	await runToolExpectResolved(agyOpus, { provider: "sub2api", model: "sub2api/gpt-6-astra" }, { provider: "sub2api", model: "gpt-6-astra" });

	// 4. Inherited model ID containing "/" stays intact (no splitting on inherited model).
	await runToolExpectResolved(orGpt5, {}, { provider: "openrouter", model: "openai/gpt-5" });

	// 5. Explicit provider + model ID containing "/" from different prefix (OpenRouter).
	await runToolExpectResolved(agyOpus, { provider: "openrouter", model: "openai/gpt-6" }, { provider: "openrouter", model: "openai/gpt-6" });

	// 6. Explicit provider + literal provider-prefixed model ID (openrouter/free) is NOT stripped.
	await runToolExpectResolved(agyOpus, { provider: "openrouter", model: "openrouter/free" }, { provider: "openrouter", model: "openrouter/free" });

	// 7. Model-only "openrouter/free" resolves to openrouter's literal ID even from another provider.
	await runToolExpectResolved(agyOpus, { model: "openrouter/free" }, { provider: "openrouter", model: "openrouter/free" });

	// 8. Model-only "provider/org/model" preserves inner slashes.
	await runToolExpectResolved(agyOpus, { model: "openrouter/openai/gpt-6" }, { provider: "openrouter", model: "openai/gpt-6" });

	// 9. Provider containing "/" matches longest known provider prefix ("corp/gw" over "corp").
	await runToolExpectResolved(agyOpus, { model: "corp/gw/org/custom-v1" }, { provider: "corp/gw", model: "org/custom-v1" });

	// 10. Model-only literal ID on active provider when no competing provider has that model ("anthropic/claude-sonnet" on openrouter).
	await runToolExpectResolved(orGpt5, { model: "anthropic/claude-sonnet" }, { provider: "openrouter", model: "anthropic/claude-sonnet" });

	// 11. Model-only ambiguous between active provider literal ID ("openrouter" + "openai/gpt-6") and known provider ("openai" + "gpt-6") -> error.
	await runToolExpectRejected(orGpt5, { model: "openai/gpt-6" }, /Ambiguous model override/);

	// 12. Whitespace-only overrides behave as omitted (inherit active non-virtual model).
	await runToolExpectResolved(orGpt5, { provider: "   ", model: "  " }, { provider: "openrouter", model: "openai/gpt-5" });

	// 13. Provider override matching active provider inherits active model ID verbatim.
	await runToolExpectResolved(orGpt5, { provider: "openrouter" }, { provider: "openrouter", model: "openai/gpt-5" });

	// 14. Provider override differing from active provider without explicit model -> rejected.
	await runToolExpectRejected(routerClaude, { provider: "sub2api" }, /differs from active provider.*Pass model explicitly/);

	// 15. Malformed leading/trailing slashes rejected cleanly.
	await runToolExpectRejected(agyOpus, { model: "sub2api/" }, /Invalid model override/);
	await runToolExpectRejected(agyOpus, { model: "sub2api/   " }, /Invalid model override/);
	await runToolExpectRejected(agyOpus, { model: "/gpt-6-astra" }, /Invalid model override/);
	await runToolExpectRejected(agyOpus, { provider: "sub2api", model: "sub2api/" }, /Invalid model override/);

	// 16. Unrecognized prefix/id when provider omitted -> rejected asking for explicit provider.
	await runToolExpectRejected(agyOpus, { model: "unknown-vendor/custom-1" }, /Pass provider explicitly/);

	// 17. Unlisted custom model ID under a known provider is preserved (Pi CLI fallback channel).
	await runToolExpectResolved(agyOpus, { model: "sub2api/unlisted-custom-id" }, { provider: "sub2api", model: "unlisted-custom-id" });
	await runToolExpectResolved(agyOpus, { provider: "sub2api", model: "unlisted-custom-id" }, { provider: "sub2api", model: "unlisted-custom-id" });

	// 18. No active model: fails when omitted, succeeds when explicit provider+model or provider/model given.
	await runToolExpectRejected(undefined, {}, /No active model/);
	await runToolExpectResolved(undefined, { provider: "sub2api", model: "gpt-6-astra" }, { provider: "sub2api", model: "gpt-6-astra" });
	await runToolExpectResolved(undefined, { model: "sub2api/gpt-6-astra" }, { provider: "sub2api", model: "gpt-6-astra" });

	// 19. Virtual extension model (api === "pi-virtual") rejected before mkdir/tmux (inherited and explicit).
	await runToolExpectRejected(agyGemini, {}, /virtual extension model/);
	await runToolExpectRejected(routerClaude, { model: "antigravity/claude-opus-5-5" }, /virtual extension model/);

	// 20. SUBAGENT_SERVICE_CHANNEL path: empty provider + provider/model works, and virtual model is rejected before mkdir/tmux.
	{
		const sessionId = randomUUID();
		const parentDir = join(agentDir, "tmux-subagents", sessionId);
		const ctx = createCtx(agyOpus, sessionId);
		execCalls.length = 0;
		await assert.rejects(
			() => runService({ task: "service task", provider: "", model: "sub2api/gpt-6.1-sol", thinking: "medium" }, ctx),
			new RegExp(TMUX_STOP_MARKER),
		);
		const runs = await readdir(parentDir);
		assert.equal(runs.length, 1);
		const spec = JSON.parse(await readFile(join(parentDir, runs[0], "spec.json"), "utf8"));
		assert.equal(spec.provider, "sub2api");
		assert.equal(spec.model, "gpt-6.1-sol");
	}
	{
		const sessionId = randomUUID();
		const parentDir = join(agentDir, "tmux-subagents", sessionId);
		const ctx = createCtx(routerClaude, sessionId);
		execCalls.length = 0;
		await assert.rejects(
			() => runService({ task: "service virtual", provider: "antigravity", model: "gemini-4-neon", thinking: "medium" }, ctx),
			/virtual extension model/,
		);
		assert.equal(execCalls.length, 0);
		assert.equal((await readdir(parentDir).catch(() => [])).length, 0);
	}

	// 21. SubagentContinuation path: preserves old non-virtual model even if parent switched, and blocks virtual model before mkdir/tmux.
	async function writeContinuationFixture(sessionId, prevProvider, prevModel) {
		const prevRunId = randomUUID();
		const childSessionId = randomUUID();
		const parentDir = join(agentDir, "tmux-subagents", sessionId);
		const prevDir = join(parentDir, prevRunId);
		const sessDir = join(prevDir, "session");
		await mkdir(sessDir, { recursive: true });
		const sessionFile = join(sessDir, `2026-12-10T00-00-00-000Z_${childSessionId}.jsonl`);
		await writeFile(
			sessionFile,
			[
				JSON.stringify({ type: "session", version: 3, id: childSessionId, timestamp: "2026-12-10T00:00:00.000Z", cwd: projectDir }),
				JSON.stringify({ type: "message", id: "m1", timestamp: "2026-12-10T00:00:01.000Z", message: { role: "user", content: "hi" } }),
			].join("\n") + "\n",
			"utf8",
		);
		const state = {
			version: 1,
			processTrackingVersion: 2,
			parentSessionId: sessionId,
			runId: prevRunId,
			childSessionId,
			role: "implementation",
			status: "completed",
			stopConfirmed: true,
			sessionFile,
			spec: {
				runId: prevRunId,
				childSessionId,
				profile: "codex",
				task: "prev",
				cwd: projectDir,
				attachmentId: prevRunId,
				tmuxSession: `pi-agent-${prevRunId}`,
				tmuxTarget: `pi-agent-${prevRunId}`,
				attachCommand: "",
				captureCommand: "",
				killCommand: "",
				provider: prevProvider,
				model: prevModel,
				thinking: "high",
				trusted: true,
				role: "implementation",
				orchestrationChild: true,
			},
			processes: [],
		};
		await writeFile(join(prevDir, "state.json"), JSON.stringify(state), "utf8");
		return { prevRunId, parentDir, sessionFile };
	}

	{
		const sessionId = randomUUID();
		const { prevRunId, parentDir, sessionFile } = await writeContinuationFixture(sessionId, "sub2api", "gpt-6-astra");
		const ctx = createCtx(agyOpus, sessionId);
		execCalls.length = 0;
		// orchestrationChild failures inside queue.run settle with status="failed" and details.error.
		const result = await runService({ continueRunId: prevRunId, task: "follow up" }, ctx);
		assert.equal(result.details.status, "failed");
		assert.match(result.details.error ?? "", new RegExp(TMUX_STOP_MARKER));
		assert.deepEqual(execCalls, [["tmux", ["-V"]]]);
		const runs = (await readdir(parentDir)).filter((id) => id !== prevRunId);
		assert.equal(runs.length, 1);
		const spec = JSON.parse(await readFile(join(parentDir, runs[0], "spec.json"), "utf8"));
		const launch = await readFile(join(parentDir, runs[0], "launch.sh"), "utf8");
		assert.equal(spec.provider, "sub2api");
		assert.equal(spec.model, "gpt-6-astra");
		assert.equal(spec.thinking, "high");
		assert.equal(spec.sessionFile, sessionFile);
		assert.ok(launch.includes(`'--session' '${sessionFile}'`), `continuation launch.sh must pass --session: ${launch}`);
	}
	{
		const sessionId = randomUUID();
		const { prevRunId, parentDir } = await writeContinuationFixture(sessionId, "antigravity", "gemini-4-neon");
		const ctx = createCtx(routerClaude, sessionId);
		execCalls.length = 0;
		await assert.rejects(
			() => runService({ continueRunId: prevRunId, task: "follow up virtual" }, ctx),
			/virtual extension model/,
		);
		assert.equal(execCalls.length, 0);
		const runs = (await readdir(parentDir)).filter((id) => id !== prevRunId);
		assert.equal(runs.length, 0, "Rejected virtual continuation must not create a new run directory");
	}

	console.log("PASS: subagent model resolution, ambiguity handling, service/continuation, and virtual-model preflight checks succeeded.");
} finally {
	for (const [k, v] of Object.entries(savedEnv)) {
		if (v === undefined) delete process.env[k];
		else process.env[k] = v;
	}
	await rm(root, { recursive: true, force: true });
}
