// regional-engines.js — リージョン生成に使うノードの切り替え(エンジン)
//
// リージョンタブの文書(bv.regional v2)は共通で、どのノードで条件づけするかだけを差し替える。
// エンジンを足すときは ENGINES に 1 件追加する:
//   nodes    … 必要なノードの class_type(1 つでも無ければ使えない)
//   lllite   … 色分け画像による配置の誘導(Anima LLLite Regional)に使うノード。"core" は ComfyUI 標準
//   build(p, ctx) … API 形式のワークフロー p にノードを足し、{ model, pos, neg, control? } を返す
//                   ctx = { doc, g(設定), model, clip, sheet(色分け画像を作る関数) }
// 生成タブから外部のワークフローに設定を渡す処理は BINDERS(class_type → 入力の差し替え)

const CORE_LLLITE = ["ModelPatchLoader", "AnimaLLLiteApply"];
const ARC_KEYS = ["red", "blue", "yellow", "green", "magenta"];
const ARC_COLORS = ["#ff0000", "#0000ff", "#ffff00", "#00ff00", "#ff00ff"];

const join = (...parts) => parts.map(s => (s ?? "").trim().replace(/^,+|,+$/g, "").trim()).filter(Boolean).join(", ");
const active = doc => doc.regions.filter(r => r.prompts.positive_source.trim() && r.strength > 0);

// Anima Regional Canvas の入力。5 色までで、領域ごとの強さ・ネガティブ・ぼかしは渡せない
async function arcInputs(doc, sheet, tooMany) {
    const regs = active(doc);
    if (regs.length > ARC_KEYS.length) throw new Error(tooMany);
    const g = doc.prompts.global, bg = doc.prompts.background;
    const out = {
        width: doc.canvas.width, height: doc.canvas.height, regional_enabled: true,
        quality_prompt: g.positive_source, scene_prompt: bg.positive_source, negative_prompt: join(g.negative_source, bg.negative_source),
        canvas_data: JSON.stringify({ data_url: await sheet(regs.map(r => r.id), ARC_COLORS) }),
    };
    ARC_KEYS.forEach((k, i) => (out[`${k}_prompt`] = regs[i]?.prompts.positive_source ?? ""));
    return out;
}

export const ENGINES = [
    {
        id: "vps", label: "VRM Pose Studio", builtin: true,
        nodes: ["VPS_RegionalPrompt", "VPS_RegionalConditioning"], lllite: "core",
        build(p, { doc, g, model, clip }) {
            p.regional = { class_type: "VPS_RegionalPrompt", inputs: { regional_json: JSON.stringify(doc) } };
            p.cond = { class_type: "VPS_RegionalConditioning", inputs: { clip, regional: ["regional", 0], base_ratio: g.baseRatio, strength: 1 } };
            return { model, pos: ["cond", 0], neg: ["cond", 1], control: ["regional", 1] };
        },
    },
    {
        id: "ppm", label: "ComfyUI-ppm (Attention Couple)", url: "https://github.com/pamparamm/ComfyUI-ppm",
        nodes: ["AttentionCouplePPM", "VPS_RegionalPrompt", "VPS_RegionalSelect"], lllite: "core",
        build(p, { doc, model, clip }) {
            p.regional = { class_type: "VPS_RegionalPrompt", inputs: { regional_json: JSON.stringify(doc) } };
            const couple = { model };
            // 0 = 背景(リージョンの外)、1〜 = プロンプトのあるリージョン(手前から)
            for (let i = 0; i <= active(doc).length; i++) {
                p[`sel${i}`] = { class_type: "VPS_RegionalSelect", inputs: { regional: ["regional", 0], index: i, include_global: true } };
                p[`enc${i}`] = { class_type: "CLIPTextEncode", inputs: { clip, text: [`sel${i}`, 1] } };
                couple[i ? `cond_${i}` : "base_cond"] = [`enc${i}`, 0];
                couple[i ? `mask_${i}` : "base_mask"] = [`sel${i}`, 0];
            }
            p.cond = { class_type: "AttentionCouplePPM", inputs: couple };
            p.neg = { class_type: "CLIPTextEncode", inputs: { clip, text: ["sel0", 2] } };
            return { model: ["cond", 0], pos: ["enc0", 0], neg: ["neg", 0], control: ["regional", 1] };
        },
    },
    {
        id: "arc", label: "Anima Regional Canvas", url: "https://github.com/ukr8b3g-cmyk/Anima_Regional_Canvas",
        nodes: ["AnimaRegionalCanvas"], lllite: "core",
        async build(p, { doc, g, model, clip, sheet, tooMany }) {
            p.cond = {
                class_type: "AnimaRegionalCanvas",
                inputs: { model, clip, batch_size: 1, brush_size: 92, region_strength: g.arcStrength, ...await arcInputs(doc, sheet, tooMany) },
            };
            return { model: ["cond", 1], pos: ["cond", 2], neg: ["cond", 3], control: ["cond", 0] };
        },
    },
    {
        id: "bv", label: "BV Node Pack", url: "https://github.com/BlackVortexAI/bv_nodepack",
        nodes: ["BV Regional Prompt", "BV Regional Anima Conditioning", "BV Regional Anima LLLite", "BV Regional Native Conditioning"], lllite: "bv",
        build(p, { doc, g, model, clip }) {
            p.regional = { class_type: "BV Regional Prompt", inputs: { regional_json: JSON.stringify(doc) } };
            if (g.backend === "anima" && g.method === "attention") {
                p.cond = {
                    class_type: "BV Regional Anima Conditioning",
                    inputs: {
                        model, clip, regional: ["regional", 0], base_mode: "disabled", base_strength: 0.2, start_percent: 0, end_percent: g.attnEnd,
                        cross_mask_strength: 1, self_mask_strength: 0, base_ratio: 0.1, cross_inject_every_n_blocks: 1, self_inject_every_n_blocks: 1,
                        regional_lora_mode: "multipass_legacy",
                    },
                };
                return { model: ["cond", 0], pos: ["cond", 1], neg: ["cond", 2] };
            }
            p.cond = {
                class_type: "BV Regional Native Conditioning",
                inputs: { regional: ["regional", 0], clip, region_strength_multiplier: 1, native_composition: g.composition, hybrid_blend_ratio: 0.35, model },
            };
            return { model: ["cond", 2], pos: ["cond", 0], neg: ["cond", 1] };
        },
    },
];

export const engineOf = id => ENGINES.find(e => e.id === id) ?? ENGINES[0];
export const ENGINE_NODES = [...new Set([...ENGINES.flatMap(e => e.nodes), ...CORE_LLLITE])];

// nodeInfo: class_type → object_info(無ければ null)。足りないノードの一覧
export const missingNodes = (engine, nodeInfo) => engine.nodes.filter(n => !nodeInfo[n]);

// 配置の誘導(Anima LLLite Regional)を足して model を返す
export function addLllite(p, engine, out, g) {
    const common = { strength: g.lllitePatchStrength, start_percent: 0, end_percent: g.llliteEnd };
    if (engine.lllite === "bv") {
        p.lllite = { class_type: "BV Regional Anima LLLite", inputs: { model: out.model, regional: ["regional", 0], model_patch_name: g.lllitePatch, ...common } };
    } else {
        p.patch = { class_type: "ModelPatchLoader", inputs: { name: g.lllitePatch } };
        p.lllite = { class_type: "AnimaLLLiteApply", inputs: { model: out.model, model_patch: ["patch", 0], image: out.control, ...common } };
    }
    return ["lllite", 0];
}

// 生成タブ: ワークフロー内のこれらのノードに、リージョンタブの設定を入れる
const jsonBinder = async ({ doc }) => ({ regional_json: JSON.stringify(doc) });
const arcBinder = ({ doc, sheet, tooMany }) => arcInputs(doc, sheet, tooMany);
export const BINDERS = {
    "VPS_RegionalPrompt": jsonBinder,
    "BV Regional Prompt": jsonBinder,
    "AnimaRegionalCanvas": arcBinder,
    "AnimaRegionalInpaintCanvas": arcBinder,
};
