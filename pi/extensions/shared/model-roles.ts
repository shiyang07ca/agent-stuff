import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export type ThinkingLevel = ReturnType<ExtensionAPI["getThinkingLevel"]>;

export interface ModelRef {
	readonly provider: string;
	readonly model: string;
}

export interface RoleModelConfig extends ModelRef {
	readonly thinking: ThinkingLevel;
}

/** 独立终审与决策咨询模型（/review 与 review_work 共用）。 */
export const REVIEWER_MODEL = {
	provider: "sub2api",
	model: "gpt-6.3-astra",
	thinking: "medium" as ThinkingLevel,
} as const satisfies RoleModelConfig;

/** 编排模式默认规划者模型。 */
export const PLANNER_MODEL = {
	provider: "sub2api",
	model: "gpt-6.3-astra",
	thinking: "high" as ThinkingLevel,
} as const satisfies RoleModelConfig;

/** 编排模式允许互切而不关闭编排的规划者模型列表。 */
export const PLANNER_MODELS = [
	{ provider: "4router", model: "claude-opus-5-5" },
	{ provider: "sub2api", model: "gpt-6.3-astra" },
] as const satisfies readonly ModelRef[];

/** 编排模式可用的实现者模型 profile。 */
export const IMPLEMENTER_MODELS = {
	sol: {
		provider: "sub2api",
		model: "gpt-6.1-sol",
		thinking: "xhigh" as ThinkingLevel,
	},
	luna: {
		provider: "sub2api",
		model: "gpt-6-luna",
		thinking: "max" as ThinkingLevel,
	},
	deepseek: {
		provider: "deepseek",
		model: "deepseek-flash",
		thinking: "max" as ThinkingLevel,
	},
} as const satisfies Record<string, RoleModelConfig>;

export type ImplementerProfileName = keyof typeof IMPLEMENTER_MODELS;
export const DEFAULT_IMPLEMENTER_PROFILE = "sol" satisfies ImplementerProfileName;

/** 供离线检查脚本校验的全部角色模型引用（去重）。 */
export function allConfiguredRoleModels(): ModelRef[] {
	const refs: ModelRef[] = [
		REVIEWER_MODEL,
		PLANNER_MODEL,
		...PLANNER_MODELS,
		...Object.values(IMPLEMENTER_MODELS),
	];
	const seen = new Set<string>();
	return refs.filter((ref) => {
		const key = `${ref.provider}/${ref.model}`;
		if (seen.has(key)) return false;
		seen.add(key);
		return true;
	});
}
