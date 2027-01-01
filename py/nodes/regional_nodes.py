"""リージョン(領域ごとのプロンプト)のノード。ComfyUI 本体の機能だけで動き、ほかのカスタムノードは要らない。

- VPS_RegionalPrompt       : リージョンタブの文書(bv.regional v2 の JSON)を読み、色分け画像も作る
- VPS_RegionalConditioning : リージョンごとのマスク付き条件づけ(ComfyUI 標準の mask / mask_strength)にする
- VPS_RegionalSelect       : 1 リージョンのマスクとプロンプトを取り出す(Attention Couple など他のノードにつなぐ用)
"""

import base64
import io
import json

import numpy as np
import torch
from PIL import Image, ImageFilter

REGIONAL = "VPS_REGIONAL"
CATEGORY = "VRM Pose Studio/regional"
MAX_SIZE = 16384

EMPTY_DOC = json.dumps({
    "schema": "bv.regional", "version": 2, "title": "", "canvas": {"width": 1024, "height": 1024},
    "prompts": {"global": {"positive_source": "", "negative_source": ""}, "background": {"positive_source": "", "negative_source": ""}},
    "regions": [],
})

# LLLite regional は「白地に、はっきり違う単色」で学習されているため、基本色から順に使う(手前のリージョンから)
CONTROL_COLORS = [
    (255, 0, 0), (0, 0, 255), (255, 255, 0), (0, 255, 0), (255, 0, 255), (0, 255, 255),
    (255, 128, 0), (128, 0, 255), (0, 128, 128), (128, 64, 0), (128, 128, 128), (0, 0, 128),
]


def _fail(msg):
    raise ValueError(f"[VRM Pose Studio] regional_json: {msg}")


def _join(*parts):
    return ", ".join(p.strip().strip(",").strip() for p in parts if p and p.strip().strip(",").strip())


def _prompts(d):
    d = d or {}
    return str(d.get("positive_source") or ""), str(d.get("negative_source") or "")


def _geometry_mask(geoms, width, height):
    """geometry(正規化座標)を width×height の 0..1 マスクにする"""
    out = np.zeros((height, width), dtype=np.float32)
    for g in geoms:
        try:
            x, y, w, h = (float(g[k]) for k in ("x", "y", "width", "height"))
        except (KeyError, TypeError, ValueError):
            _fail("geometry needs x / y / width / height")
        x0, y0 = max(0, round(x * width)), max(0, round(y * height))
        x1, y1 = min(width, round((x + w) * width)), min(height, round((y + h) * height))
        if x1 <= x0 or y1 <= y0:
            continue
        kind = g.get("type")
        if kind == "rect":
            part = np.ones((y1 - y0, x1 - x0), dtype=np.float32)
        elif kind == "raster_mask":
            try:
                raw = base64.b64decode(str(g.get("data_url", "")).partition(",")[2], validate=True)
                with Image.open(io.BytesIO(raw)) as im:
                    alpha = im.convert("RGBA").getchannel("A")
            except Exception as e:
                raise ValueError(f"[VRM Pose Studio] regional_json: broken mask image ({e})") from e
            if alpha.size != (x1 - x0, y1 - y0):
                alpha = alpha.resize((x1 - x0, y1 - y0), Image.BILINEAR)
            part = np.asarray(alpha, dtype=np.float32) / 255.0
        else:
            _fail(f"unsupported geometry type '{kind}' (rect / raster_mask only)")
        view = out[y0:y1, x0:x1]
        if g.get("operation") == "subtract":
            np.minimum(view, 1.0 - part, out=view)
        else:
            np.maximum(view, part, out=view)
    return out


def parse_document(text):
    """bv.regional v2 の JSON → { width, height, pos, neg, bg_pos, bg_neg, regions: [手前から順] }"""
    try:
        doc = json.loads(text or EMPTY_DOC)
    except (TypeError, ValueError) as e:
        raise ValueError(f"[VRM Pose Studio] regional_json is not valid JSON: {e}") from e
    if not isinstance(doc, dict) or doc.get("schema") != "bv.regional" or doc.get("version") != 2:
        _fail("expected a bv.regional v2 document (copy it from the Regions tab)")
    try:
        width, height = int(doc["canvas"]["width"]), int(doc["canvas"]["height"])
    except (KeyError, TypeError, ValueError):
        _fail("canvas width / height is missing")
    if not (16 <= width <= MAX_SIZE and 16 <= height <= MAX_SIZE):
        _fail(f"canvas size {width}x{height} is out of range")

    prompts = doc.get("prompts") or {}
    pos, neg = _prompts(prompts.get("global"))
    bg_pos, bg_neg = _prompts(prompts.get("background"))
    regions = []
    for r in sorted(doc.get("regions") or [], key=lambda r: r.get("priority", 0)):
        if not r.get("enabled", True):
            continue
        r_pos, r_neg = _prompts(r.get("prompts"))
        hard = _geometry_mask(r.get("geometry") or [], width, height)
        mask = hard
        feather = float((r.get("mask") or {}).get("feather") or 0) * min(width, height)
        if feather > 0.5:
            im = Image.fromarray((hard * 255).round().astype(np.uint8)).filter(ImageFilter.GaussianBlur(feather / 2))
            mask = np.asarray(im, dtype=np.float32) / 255.0
        regions.append({
            "name": str(r.get("name") or f"Region {len(regions) + 1}"), "pos": r_pos, "neg": r_neg,
            "strength": max(0.0, float(r.get("strength", 1.0))), "hard": hard, "mask": torch.from_numpy(mask.copy()),
        })
    return {"width": width, "height": height, "pos": pos, "neg": neg, "bg_pos": bg_pos, "bg_neg": bg_neg, "regions": regions}


def control_image(reg):
    """白地に、リージョンを単色で塗った画像(奥から塗るので手前が勝つ)"""
    img = np.ones((reg["height"], reg["width"], 3), dtype=np.float32)
    for i in reversed(range(len(reg["regions"]))):
        img[reg["regions"][i]["hard"] >= 0.5] = np.array(CONTROL_COLORS[i % len(CONTROL_COLORS)], dtype=np.float32) / 255.0
    return torch.from_numpy(img).unsqueeze(0)


def active_regions(reg):
    # プロンプトが空のリージョンは条件づけを作らず、背景と同じ扱いにする
    return [r for r in reg["regions"] if r["pos"].strip() and r["strength"] > 0]


def background_mask(reg):
    rest = torch.ones((reg["height"], reg["width"]))
    for r in active_regions(reg):
        rest = rest - r["mask"]
    return rest.clamp(0.0, 1.0)


def _encode(clip, text):
    if clip is None:
        raise ValueError("[VRM Pose Studio] CLIP input is empty. Connect a text encoder.")
    return clip.encode_from_tokens_scheduled(clip.tokenize(text))


def _masked(cond, mask):
    return [[c[0], {**c[1], "mask": mask.unsqueeze(0), "set_area_to_bounds": False, "mask_strength": 1.0}] for c in cond]


class VPS_RegionalPrompt:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"regional_json": ("STRING", {
            "multiline": True, "default": EMPTY_DOC,
            "tooltip": "bv.regional v2 document. Filled in automatically when the workflow runs from the studio's Generate tab; or paste it from Regions > JSON.",
        })}}

    RETURN_TYPES = (REGIONAL, "IMAGE", "INT", "INT")
    RETURN_NAMES = ("regional", "control_image", "width", "height")
    OUTPUT_TOOLTIPS = (None, "Solid colour per region on white, for Anima LLLite Regional (Apply Anima LLLite)", None, None)
    FUNCTION = "parse"
    CATEGORY = CATEGORY

    def parse(self, regional_json):
        reg = parse_document(regional_json)
        return (reg, control_image(reg), reg["width"], reg["height"])


class VPS_RegionalConditioning:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "clip": ("CLIP",),
            "regional": (REGIONAL,),
            "base_ratio": ("FLOAT", {"default": 0.1, "min": 0.0, "max": 0.9, "step": 0.05,
                                     "tooltip": "How much of the whole-image prompt is mixed into the regions. 0 = regions only; higher = smoother composition, weaker separation"}),
            "strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 5.0, "step": 0.05, "tooltip": "Multiplier for every region's strength"}),
        }}

    RETURN_TYPES = ("CONDITIONING", "CONDITIONING")
    RETURN_NAMES = ("positive", "negative")
    FUNCTION = "build"
    CATEGORY = CATEGORY

    def build(self, clip, regional, base_ratio=0.1, strength=1.0):
        regions = active_regions(regional)
        # ComfyUI は重なった条件づけを重みの合計で割る。全体の分を「1 − リージョンの重み」にしておけば、
        # どの画素も重みの合計が 0 にならず、強さ 1 未満のときは足りない分を全体のプロンプトが受け持つ
        weights = [(r["mask"] * r["strength"] * strength * (1.0 - base_ratio)) for r in regions]
        rest = torch.ones((regional["height"], regional["width"]))
        for w in weights:
            rest = rest - w
        rest = rest.clamp(0.0, 1.0)

        def combine(base_text, texts):
            base = _encode(clip, base_text)
            if not any(t is not None for t in texts):
                return base
            out = _masked(base, rest)
            for text, w in zip(texts, weights):
                out += _masked(_encode(clip, text), w)
            return out

        pos = combine(_join(regional["pos"], regional["bg_pos"]), [_join(regional["pos"], r["pos"]) for r in regions])
        # ネガティブは、リージョン別に書かれたときだけ分ける(分けるとステップごとの計算が増えるため)
        split = any(r["neg"].strip() for r in regions)
        neg = combine(_join(regional["neg"], regional["bg_neg"]), [_join(regional["neg"], r["neg"]) if split else None for r in regions])
        return (pos, neg)


class VPS_RegionalSelect:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "regional": (REGIONAL,),
            "index": ("INT", {"default": 1, "min": 0, "max": 64, "tooltip": "0 = background (everything outside the regions), 1 = front region, 2 = next..."}),
            "include_global": ("BOOLEAN", {"default": True, "tooltip": "Put the whole-image prompt in front of the region's prompt"}),
        }}

    RETURN_TYPES = ("MASK", "STRING", "STRING", "STRING")
    RETURN_NAMES = ("mask", "positive", "negative", "name")
    FUNCTION = "select"
    CATEGORY = CATEGORY

    def select(self, regional, index=1, include_global=True):
        g_pos, g_neg = (regional["pos"], regional["neg"]) if include_global else ("", "")
        if index == 0:
            return (background_mask(regional).unsqueeze(0), _join(g_pos, regional["bg_pos"]), _join(g_neg, regional["bg_neg"]), "background")
        regions = active_regions(regional)
        if index > len(regions):   # リージョンが減っても、つないだワークフローがそのまま動くように空を返す
            return (torch.zeros((1, regional["height"], regional["width"])), _join(g_pos), _join(g_neg), "")
        r = regions[index - 1]
        return (r["mask"].unsqueeze(0), _join(g_pos, r["pos"]), _join(g_neg, r["neg"]), r["name"])


NODE_CLASS_MAPPINGS = {
    "VPS_RegionalPrompt": VPS_RegionalPrompt,
    "VPS_RegionalConditioning": VPS_RegionalConditioning,
    "VPS_RegionalSelect": VPS_RegionalSelect,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "VPS_RegionalPrompt": "Regional Prompt (VPS)",
    "VPS_RegionalConditioning": "Regional Conditioning (VPS)",
    "VPS_RegionalSelect": "Regional Select (VPS)",
}
