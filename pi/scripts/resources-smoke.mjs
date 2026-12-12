// Load the real package with Pi's SDK, without reading user state or sending a model request.
import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const packageRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const root = await mkdtemp(join(tmpdir(), "agent-resources-"));
// Set before importing the SDK: resource discovery must never visit the real HOME.
process.env.HOME = root;
process.env.PI_CODING_AGENT_DIR = join(root, ".pi/agent");
process.env.PI_OFFLINE = "1";
try {
  await mkdir(process.env.PI_CODING_AGENT_DIR, { recursive: true });
  const { DefaultResourceLoader, SettingsManager, ModelRuntime } = await import("@earendil-works/pi-coding-agent");
  const { createJiti } = await import("jiti");
  const shared = join(packageRoot, "../config/pi");
  const settings = JSON.parse(await readFile(join(shared, "settings.json"), "utf8"));
  const loader = new DefaultResourceLoader({
    cwd: root,
    agentDir: process.env.PI_CODING_AGENT_DIR,
    settingsManager: SettingsManager.inMemory({ ...settings, packages: [packageRoot] }),
    noContextFiles: true,
  });
  await loader.reload();
  const extensions = loader.getExtensions();
  assert.deepEqual(extensions.errors, [], "Pi extension load errors");
  const expected = (await readdir(join(packageRoot, "extensions"))).filter(name => name.endsWith(".ts"));
  assert.equal(extensions.extensions.length, expected.length, "All declared extensions must load");
  for (const result of [loader.getSkills(), loader.getPrompts(), loader.getThemes()]) {
    assert.deepEqual(result.diagnostics, [], "Resource diagnostics");
  }
  const skills = loader.getSkills().skills;
  const prompts = loader.getPrompts().prompts;
  const themes = loader.getThemes().themes;
  assert.deepEqual(skills.map(s => s.name).sort(), ["native-web-search", "pi-share", "summarize", "update-changelog"]);
  assert.ok(skills.every(s => !s.disableModelInvocation));
  assert.deepEqual(prompts.map(p => p.name).sort(), ["explain", "onboard", "plan", "refine", "reflect"]);
  const registered = extensions.extensions.flatMap(e => [...e.commands.values()]);
  for (const command of [...registered, ...prompts]) assert.match(command.description, /\p{Script=Han}/u, command.name);
  for (const prompt of prompts) assert.match(prompt.argumentHint, /\p{Script=Han}/u, prompt.name);
  const commands = registered.map(command => command.name);
  const names = [...commands, ...prompts.map(p => p.name)];
  assert.equal(new Set(names).size, names.length, "Duplicate package command");
  for (const name of ["orchestrate", "next", "discuss", "recap", "usage", "review"]) assert.ok(commands.includes(name));
  for (const retired of ["session-breakdown", "end-review"]) assert.ok(!commands.includes(retired));
  const review = registered.find(command => command.name === "review");
  const notices = [];
  const ctxNoUI = { hasUI: false, ui: { notify: message => notices.push(message) } };
  await review.handler(" off ", ctxNoUI);
  await review.handler("branch off", ctxNoUI);
  assert.deepEqual(notices, ["结束审查需要交互模式。", "审查需要交互模式。"]);
  assert.equal(themes.length, 3);
  const runtime = await ModelRuntime.create({
    modelsPath: join(shared, "models.json"),
    authPath: join(root, "auth.json"),
    modelsStorePath: join(root, "models-store.json"),
    refreshOnCreate: false,
    allowModelNetwork: false,
  });
  assert.equal(runtime.getError(), undefined, "Pi model schema and provider composition");
  for (const reference of [
    `${settings.defaultProvider}/${settings.defaultModel}`,
    ...settings.enabledModels,
    settings.webSearch.model,
  ]) {
    const slash = reference.indexOf("/");
    assert.ok(runtime.getModel(reference.slice(0, slash), reference.slice(slash + 1)), `Missing model ${reference}`);
  }
  const { modes } = JSON.parse(await readFile(join(shared, "modes.json"), "utf8"));
  for (const [name, { provider, modelId }] of Object.entries(modes)) {
    assert.ok(runtime.getModel(provider, modelId), `Missing model ${provider}/${modelId} for mode ${name} in modes.json`);
  }
  const jiti = createJiti(import.meta.url, { interopDefault: true });
  const shortcuts = await jiti.import(join(packageRoot, "extensions/workflow-shortcuts.ts"));
  const handlers = new Map();
  let prompt;
  shortcuts.default({
    on: (name, fn) => handlers.set(name, fn),
    registerCommand: (name, command) => handlers.set(name, command.handler),
    sendUserMessage(text, options) {
      assert.equal(options.deliverAs, "followUp");
      prompt = text;
    },
  });
  const branch = [];
  const ctx = {
    hasPendingMessages: () => false,
    sessionManager: { getBranch: () => branch, getLeafId: () => branch.at(-1)?.id ?? null },
  };
  const recap = (args = "--since-me") => handlers.get("recap")(args, ctx);
  const input = (source, text) => {
    handlers.get("input")({ source, text }, ctx);
    branch.push({ type: "message", id: String(branch.length), message: { role: "user", content: [{ type: "text", text }] } });
  };
  input("interactive", "private request");
  await recap("--since-me changes");
  assert.match(prompt, /倒数第 1 条/);
  assert.ok(prompt.endsWith("changes") && !prompt.includes("private request"));
  input("extension", prompt);
  input("extension", "continue");
  await recap();
  assert.match(prompt, /倒数第 3 条/);
  await recap("--since-me-too");
  assert.ok(prompt.includes("全局上下文") && prompt.endsWith("--since-me-too"));
  await handlers.get("recap")("--since-me", { ...ctx, hasPendingMessages: () => true });
  assert.match(prompt, /无法确认/);
  branch.push({ id: "compact", type: "compaction" });
  await recap();
  assert.match(prompt, /无法确认/);
  input("interactive", "after compaction");
  await recap();
  assert.match(prompt, /倒数第 1 条/);
  handlers.get("session_start")();
  await recap();
  assert.match(prompt, /无法确认/);
  const roleModels = await jiti.import(join(packageRoot, "extensions/shared/model-roles.ts"));
  const configuredRoles = roleModels.allConfiguredRoleModels();
  assert.ok(configuredRoles.length > 0, "Shared role model configuration must declare at least one model");
  for (const ref of configuredRoles) {
    assert.ok(
      runtime.getModel(ref.provider, ref.model),
      `Missing role model ${ref.provider}/${ref.model} from extensions/shared/model-roles.ts`,
    );
  }
  console.log(`PASS: ${expected.length} extensions, ${skills.length} skills, ${prompts.length} prompts, ${themes.length} themes, ${configuredRoles.length} role models and configured models load with Pi; no network or user state.`);
} finally {
  await rm(root, { recursive: true, force: true });
}
