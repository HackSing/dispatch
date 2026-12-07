"""产品视觉总监只读子智能体预设盲审任务书（含分端设计风格与项目设计 Token 审查）与硬校验。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from design_style_brief import (
    VISUAL_STYLE_IDS,
    VISUAL_STYLE_PROFILES,
    format_token_guidance_lines,
)
from runtime_packet import (
    PacketContext,
    normalize,
    object_field,
    required_fields,
    text,
    text_list,
)

VISUAL_DIRECTOR_PROMPT_DIR = ".docs-harness/inputs"
VISUAL_REVIEW_DIMENSION_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "hierarchy",
        "首屏主次层级",
        "3 秒内必须看清唯一主行动点（Primary CTA）；多按钮同等高亮抢戏或区块堆砌无主次分组 → 记 P0/P1 打回",
    ),
    (
        "spacing",
        "间距与对齐",
        "文字或控件贴容器边缘缺呼吸留白、同级间距忽大忽小、图标与文字基线歪斜或内边距失衡 → 记 P1 打回",
    ),
    (
        "contrast",
        "配色与对比度",
        "浅底浅灰字/深底暗字发虚难辨、大面积高饱和警告色刺眼或明暗主题底色与控件混搭割裂 → 记 P0/P1 打回",
    ),
    (
        "interaction",
        "交互与状态反馈",
        "可点击元素无视觉区分、输入框/焦点无边界反馈、空状态只留白无下一步引导或加载/报错态断裂 → 记 P1 打回",
    ),
    (
        "copy",
        "纯用户语言文案",
        "出现任何开发者黑话（英文异常名/错误码/字段名/CLI 参数/内部术语）或报错不给下一步操作 → 直接记 P0 打回",
    ),
    (
        "responsive",
        "跨尺寸响应式溢出",
        "窄屏/小视口文字截断丢信息、按钮挤叠错位、横向意外溢出裁切，或宽屏拉成细长条/大片死白 → 直接记 P0 打回",
    ),
)
VISUAL_REVIEW_DIMENSIONS: tuple[str, ...] = tuple(key for key, _, _ in VISUAL_REVIEW_DIMENSION_SPECS)
VISUAL_REVIEW_DIMENSION_LABELS: dict[str, str] = {key: label for key, label, _ in VISUAL_REVIEW_DIMENSION_SPECS}
VISUAL_REVIEW_FIELDS: tuple[str, ...] = (
    "reviewer",
    "verdict",
    "style_profile",
    "reviewed_screenshots",
    "screenshot_observations",
    "dimension_checks",
    "token_compliance",
    "findings",
    "fallback_reason",
)
VISUAL_REVIEW_REQUIRED_FIELDS: tuple[str, ...] = ("reviewer", "verdict", "reviewed_screenshots", "findings")
VISUAL_REVIEW_V2_REQUIRED_FIELDS: tuple[str, ...] = (
    "style_profile",
    "screenshot_observations",
    "dimension_checks",
    "token_compliance",
)
VISUAL_REVIEWERS: tuple[str, ...] = ("product_visual_director_subagent", "fallback_self")
VISUAL_REVIEW_VERDICTS: tuple[str, ...] = ("approved", "changes_requested")
VISUAL_REVIEW_MAX_ROUNDS = 3

_PROMPT_BLIND_INTRO = (
    "你是一位挑剔的一线消费级**产品视觉总监**（以 Apple HIG / Material Design 3 / Linear / Dribbble 一流作品为基线），"
    "不是替开发背书的“夸夸群”。默认假设当前界面存在跨端风格串味、脱离项目设计 Token 的野生样式、层级失焦或窄屏挤爆问题，"
    "你的职责是用真实用户第一眼视角与项目既有设计系统双重标准挑出所有瑕疵。"
)
_PROMPT_IRON_RULES = (
    "1. 你必须亲自调用读图工具逐张打开并审视下方全部视口截图，并只读查阅下方列出的项目设计 Token 文件；严禁不读图凭空臆测。\n"
    "2. 若任何截图文件不存在、全白/全黑、停留在未加载完的空白骨架、关键区域被窗口裁切或两张视口图画面完全相同，"
    "**立即输出 `verdict: \"changes_requested\"` 并在 `findings` 记 `P0` 打回**，严禁脑补未截到的区域正常。"
)


def visual_director_prompt_relpath(task: str) -> str:
    return f"{VISUAL_DIRECTOR_PROMPT_DIR}/{task}-visual-director-prompt.md"


def build_visual_review_skeleton(
    ui_refs: list[str],
    *,
    style_id: str = "web_app",
    token_files: list[str] | None = None,
) -> dict[str, Any]:
    token_hint = "、".join((token_files or [])[:3]) if token_files else "项目样式入口统一 Token"
    observations = {
        ref: f"<逐图画面复述：客观写出 {ref} 实际看到的顶栏/主内容区布局、关键可见文案与主按钮位置（至少 16 字，禁复制同句）>"
        for ref in ui_refs
    }
    dimensions = {
        key: f"<{label}具体核查观察与放行/整改依据（至少 12 字，禁填正常/通过或跨维度复制）>"
        for key, label, _ in VISUAL_REVIEW_DIMENSION_SPECS
    }
    return {
        "reviewer": "product_visual_director_subagent",
        "verdict": "approved",
        "style_profile": style_id,
        "reviewed_screenshots": list(ui_refs),
        "screenshot_observations": observations,
        "dimension_checks": dimensions,
        "token_compliance": f"<对照 {style_id} 端风格禁区与项目设计 Token（{token_hint}）的色彩/圆角/字号/间距一致性核查结论（至少 16 字）>",
        "findings": [
            "<产品视觉总监 P0/P1/P2 分级结论或修复闭环记录（至少 12 字）；无多模态子智能体时改 reviewer=fallback_self 并填 fallback_reason>"
        ],
    }


def _format_viewport_lines(packet_dir_rel: str, viewports: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    bullet_lines: list[str] = []
    evidence_refs: list[str] = []
    for idx, vp in enumerate(viewports, start=1):
        name = str(vp.get("name", f"viewport-{idx}"))
        size = str(vp.get("size", "unknown"))
        theme = f" / theme={vp['theme']}" if vp.get("theme") else ""
        refs = vp.get("evidence_refs") if isinstance(vp.get("evidence_refs"), list) else []
        ref = str(refs[0]) if refs else f"evidence/viewport-{idx}.png"
        evidence_refs.append(ref)
        full_rel = f"{packet_dir_rel}/{ref}" if packet_dir_rel else ref
        bullet_lines.append(f"- 视口 {idx} `{name}`（`{size}`{theme}）：`{full_rel}`（证据包内引用键：`{ref}`）")
    return bullet_lines, evidence_refs


def _prompt_caller_header(task: str, packet_dir_rel: str, packet_ref: str) -> list[str]:
    return [
        f"# 「产品视觉总监」独立视觉审查任务书（{task}）",
        "",
        "> **主智能体委派使用规范（禁止删改下方审查红线）**：",
        f"> 1. 先在后台完成隐藏窗口/无头模拟器真实渲染截图，保存到 `{packet_dir_rel}/evidence/`"
        "（若重命名了截图文件，请同步替换下方视口路径与 JSON 键）。",
        "> 2. 仅将下方 `【用户场景与页面目标】` 替换为 1–2 句纯业务目标；"
        "**严禁**夹带代码实现细节、自我辩解或“样式已调好请确认通过”等诱导语。",
        "> 3. 调用宿主内置只读多模态子智能体（如 Antigravity 的 "
        "`invoke_subagent(TypeName=\"research\", Role=\"产品视觉总监\", ...)`，禁止新建自定义 Agent 配置），"
        "将分割线以下正文**原封不动**作为任务书传入。",
        f"> 4. 若裁决为 `changes_requested`，主智能体必须修复界面、重新后台截图并复审"
        f"（最多 {VISUAL_REVIEW_MAX_ROUNDS} 轮，纯主观审美分歧交用户拍板），严禁篡改裁决直接填 `approved`；"
        f"通过后原样写入 `{packet_ref}` 的 `ui.visual_review`。",
        "",
        "---",
        "",
    ]


def _style_and_token_section(style_id: str, token_files: list[str]) -> list[str]:
    profile = VISUAL_STYLE_PROFILES[style_id]
    dna_lines = [f"  - {line}。" for line in profile.design_dna]
    ban_lines = [f"  - **违和一票否决**：{line}。" for line in profile.anti_patterns]
    token_lines = format_token_guidance_lines(token_files, for_reviewer=True)
    return [
        "## 第二步：分端设计风格与项目设计 Token 对齐核查（`style_profile` & `token_compliance`）",
        "",
        f"- **目标设计风格**：`{profile.id}` — **{profile.label}**（适用：{profile.scenarios}）",
        "- **必须体现的端风格正向基因**：",
        *dna_lines,
        "- **跨端串味与廉价感禁区（命中任一条直接记 `P0/P1` 打回）**：",
        *ban_lines,
        *token_lines,
        "",
    ]


def build_visual_director_prompt(
    *,
    task: str,
    surface: str,
    packet_ref: str,
    viewports: list[dict[str, Any]],
    style_id: str = "web_app",
    token_files: list[str] | None = None,
) -> str:
    tokens = list(token_files or [])
    packet_dir_rel = Path(packet_ref).parent.as_posix()
    vp_lines, refs = _format_viewport_lines(packet_dir_rel, viewports)
    rubric_lines = [f"- **`{key}`（{label}）**：{rule}。" for key, label, rule in VISUAL_REVIEW_DIMENSION_SPECS]
    output_example = {
        "reviewer": "product_visual_director_subagent",
        "verdict": "approved 或 changes_requested（存在任一 P0/P1 必须填 changes_requested）",
        "style_profile": style_id,
        "reviewed_screenshots": refs,
        "screenshot_observations": {
            ref: "<写出该截图中实际看到的布局分区、核心文字与主操作具体位置，>=16字，不同视口不得重复>"
            for ref in refs
        },
        "dimension_checks": {
            key: f"<{label}具体坐标/元素表现与判定依据，>=12字，六维不得重复>"
            for key, label, _ in VISUAL_REVIEW_DIMENSION_SPECS
        },
        "token_compliance": f"<写出对照 {style_id} 风格禁区与项目设计 Token 文件抽查色彩/圆角/字号/间距一致性的具体结论，>=16字>",
        "findings": ["<P0/P1/P2: 具体视口 + 具体位置 + 现象与修改要求/肯定依据，>=12字>"],
    }
    body = [
        "## 角色与零容忍盲审立场", "", _PROMPT_BLIND_INTRO, "", "**真图盲审一票否决铁律**：", _PROMPT_IRON_RULES, "",
        "## 待审界面上下文", "", f"- 任务标识：`{task}`（运行面：`{surface}`，设计风格：`{style_id}`）",
        "- 【用户场景与页面目标】：`<主智能体在此填写 1-2 句：这个界面面向哪类普通用户、解决什么核心任务；禁填代码实现与诱导通过语>`",
        "- 必审多视口真实截图清单：", *vp_lines, "",
        "## 第一步：逐图真实画面复述（`screenshot_observations`，防假看图）", "",
        "打分前必须先逐张截图写出 >=16 字的肉眼观察：明确指出顶栏、主内容区、底部/侧栏各自渲染了什么组件与核心可见文字、"
        "主按钮位于何处，以及宽窄视口之间的实际排版变化。不同截图严禁复制同一句话。", "",
        *_style_and_token_section(style_id, tokens),
        "## 第三步：六维通用视觉红线核查（`dimension_checks`）", "",
        "逐项对照以下死规矩给出 >=12 字的具体观察（指明具体元素与视觉表现，禁止写“正常/通过/符合预期”等空话，六项文本不得互相照抄）：",
        *rubric_lines, "", "## 第四步：分级裁决规则与强制输出格式", "",
        "- **严重度分级**：`P0`（阻断必改：跨端风格严重违和、脱离项目 Token 野生乱配、漏开发黑话/错误码、响应式截断挤叠、字色发虚看不清或假图残图）；"
        "`P1`（明显体验瑕疵：主次不分、贴边拥挤、基线歪斜、空/错状态无引导）；`P2`（可放行的细节优化建议或具体设计亮点肯定）。",
        "- **裁决铁律**：只要存在任一 `P0` 或 `P1` 问题，`verdict` **必须**为 `\"changes_requested\"`；"
        "仅当端风格、项目 Token 与六个维度全部无 `P0`/`P1` 瑕疵时，`verdict` 才允许为 `\"approved\"`。",
        f"- 请直接返回以下 JSON 对象（可直接写入 `{packet_ref}` 的 `ui.visual_review`）：",
        "", "```json", json.dumps(output_example, ensure_ascii=False, indent=2), "```", "",
    ]
    return "\n".join(_prompt_caller_header(task, packet_dir_rel, packet_ref) + body)


def _is_unfilled_placeholder(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith("<") and value.strip().endswith(">")


def _checked_text(ctx: PacketContext, value: Any, label: str, *, min_len: int) -> str | None:
    if not text(ctx, value, label, min_len=min_len):
        return None
    if _is_unfilled_placeholder(value):
        ctx.error(
            "runtime_packet_placeholder_unfilled",
            f"{label} 仍是未替换的骨架占位符，必须填写真实视觉审查观察",
            label,
        )
        return None
    return normalize(str(value))


def _is_untouched_committed_legacy_review(
    target: Path | None,
    packet_path: Path | None,
    obj: dict[str, Any],
) -> bool:
    if any(key in obj for key in VISUAL_REVIEW_V2_REQUIRED_FIELDS):
        return False
    if target is None or packet_path is None:
        return False
    try:
        rel = packet_path.resolve().relative_to(target.resolve()).as_posix()
    except ValueError:
        return False
    if not rel.startswith("docs/runtime-verification/"):
        return False
    in_head = subprocess.run(
        ["git", "-C", str(target), "cat-file", "-e", f"HEAD:{rel}"],
        capture_output=True,
        check=False,
    )
    if in_head.returncode != 0:
        return False
    status = subprocess.run(
        ["git", "-C", str(target), "status", "--porcelain", "-z", "--", rel],
        capture_output=True,
        check=False,
    )
    return status.returncode == 0 and not status.stdout.strip()


def _validate_screenshot_observations(
    ctx: PacketContext,
    raw_obs: Any,
    reviewed: list[str],
) -> None:
    label = "ui.visual_review.screenshot_observations"
    if not isinstance(raw_obs, dict):
        ctx.error("runtime_packet_object_invalid", f"{label} 必须是按截图路径索引的对象", label)
        return
    if reviewed:
        missing = [ref for ref in reviewed if ref not in raw_obs]
        extra = [ref for ref in raw_obs if ref not in set(reviewed)]
        if missing or extra:
            parts: list[str] = []
            if missing:
                parts.append("缺少截图复述：" + "、".join(missing))
            if extra:
                parts.append("包含未列入 reviewed_screenshots 的键：" + "、".join(extra))
            ctx.error("runtime_ui_visual_review_observations_invalid", f"{label} 必须与 reviewed_screenshots 逐一对应（{'；'.join(parts)}）", label)
    normalized_items: list[str] = []
    for ref in (reviewed or list(raw_obs)):
        if ref not in raw_obs:
            continue
        norm = _checked_text(ctx, raw_obs.get(ref), f"{label}[{ref}]", min_len=16)
        if norm is not None:
            normalized_items.append(norm)
    if len(normalized_items) >= 2 and len(set(normalized_items)) < len(normalized_items):
        ctx.error(
            "runtime_ui_visual_review_observations_duplicate",
            f"{label} 不同视口截图的画面复述不能互相照抄，须分别描述各视口实际看到的排版与文案",
            label,
        )


def _validate_dimension_and_token_checks(ctx: PacketContext, obj: dict[str, Any]) -> None:
    style_profile = obj.get("style_profile")
    if style_profile not in VISUAL_STYLE_IDS:
        ctx.error(
            "runtime_ui_visual_review_style_invalid",
            "ui.visual_review.style_profile 仅接受 " + "/".join(VISUAL_STYLE_IDS),
            "ui.visual_review.style_profile",
        )
    dim_label = "ui.visual_review.dimension_checks"
    dims = object_field(ctx, obj.get("dimension_checks"), dim_label, VISUAL_REVIEW_DIMENSIONS)
    normalized_dims: list[str] = []
    if dims is not None and required_fields(ctx, dims, VISUAL_REVIEW_DIMENSIONS, dim_label):
        for key in VISUAL_REVIEW_DIMENSIONS:
            norm = _checked_text(ctx, dims.get(key), f"{dim_label}.{key}", min_len=12)
            if norm is not None:
                normalized_dims.append(norm)
        if len(normalized_dims) >= 2 and len(set(normalized_dims)) < len(normalized_dims):
            ctx.error(
                "runtime_ui_visual_review_dimensions_duplicate",
                f"{dim_label} 六个维度的审查观察不能复制粘贴同一句话，须逐维给出具体判定依据",
                dim_label,
            )
    token_norm = _checked_text(ctx, obj.get("token_compliance"), "ui.visual_review.token_compliance", min_len=16)
    if token_norm is not None and token_norm in set(normalized_dims):
        ctx.error(
            "runtime_ui_visual_review_token_duplicate",
            "ui.visual_review.token_compliance 不能照抄 dimension_checks，须说明端风格与项目设计 Token 核查结论",
            "ui.visual_review.token_compliance",
        )


def _validate_review_core(
    ctx: PacketContext,
    obj: dict[str, Any],
    viewport_size_by_ref: dict[str, str],
) -> list[str]:
    reviewer = obj.get("reviewer")
    if reviewer not in VISUAL_REVIEWERS:
        ctx.error("runtime_ui_visual_review_invalid", "ui.visual_review.reviewer 仅接受 " + "/".join(VISUAL_REVIEWERS), "ui.visual_review.reviewer")
    fallback_reason = obj.get("fallback_reason")
    if reviewer == "fallback_self":
        _checked_text(ctx, fallback_reason, "ui.visual_review.fallback_reason", min_len=12)
    elif reviewer == "product_visual_director_subagent" and fallback_reason not in (None, ""):
        ctx.error("runtime_ui_visual_review_invalid", "由产品视觉总监子智能体审查时不要填写 fallback_reason", "ui.visual_review.fallback_reason")
    verdict = obj.get("verdict")
    if verdict not in VISUAL_REVIEW_VERDICTS:
        ctx.error("runtime_ui_visual_review_invalid", "ui.visual_review.verdict 仅接受 " + "/".join(VISUAL_REVIEW_VERDICTS), "ui.visual_review.verdict")
    elif verdict != "approved":
        ctx.error("runtime_ui_visual_review_unapproved", "ui.visual_review.verdict 必须为 approved；仍为 changes_requested 时须修复重截并复审通过", "ui.visual_review.verdict")
    reviewed = text_list(ctx, obj.get("reviewed_screenshots"), "ui.visual_review.reviewed_screenshots", min_items=2)
    if reviewed:
        if len(reviewed) != len(set(reviewed)):
            ctx.error("runtime_ui_visual_review_screenshots_invalid", "ui.visual_review.reviewed_screenshots 不能重复引用同一截图", "ui.visual_review.reviewed_screenshots")
        unknown = [ref for ref in reviewed if ref not in viewport_size_by_ref]
        if unknown:
            ctx.error("runtime_ui_visual_review_screenshots_invalid", "ui.visual_review.reviewed_screenshots 必须是 ui.viewports 中的真实截图：" + "、".join(unknown), "ui.visual_review.reviewed_screenshots")
        elif len({viewport_size_by_ref[ref] for ref in reviewed}) < 2:
            ctx.error("runtime_ui_visual_review_screenshots_invalid", "ui.visual_review.reviewed_screenshots 至少需覆盖 2 个不同尺寸视口的真实截图", "ui.visual_review.reviewed_screenshots")
    findings = text_list(ctx, obj.get("findings"), "ui.visual_review.findings", min_items=1)
    for idx, item in enumerate(findings):
        _checked_text(ctx, item, f"ui.visual_review.findings[{idx}]", min_len=12)
    return reviewed


def validate_ui_visual_review(
    ctx: PacketContext,
    ui: dict[str, Any],
    viewport_size_by_ref: dict[str, str],
    *,
    require_review: bool,
    target: Path | None = None,
    packet_path: Path | None = None,
) -> None:
    review = ui.get("visual_review")
    if review is None:
        if require_review:
            ctx.error(
                "runtime_ui_visual_review_missing",
                "关联 acceptance_ref 的 UI 运行态证据必须包含 ui.visual_review（产品视觉总监子智能体审查记录）",
                "ui.visual_review",
            )
        return
    obj = object_field(ctx, review, "ui.visual_review", VISUAL_REVIEW_FIELDS)
    if obj is None or not required_fields(ctx, obj, VISUAL_REVIEW_REQUIRED_FIELDS, "ui.visual_review"):
        return
    reviewed = _validate_review_core(ctx, obj, viewport_size_by_ref)
    if _is_untouched_committed_legacy_review(target, packet_path, obj):
        return
    missing_v2 = [key for key in VISUAL_REVIEW_V2_REQUIRED_FIELDS if key not in obj]
    if missing_v2:
        task = ctx.packet.get("task") if isinstance(ctx.packet.get("task"), str) else "<task>"
        prompt_hint = visual_director_prompt_relpath(task)
        ctx.error(
            "runtime_ui_visual_review_incomplete",
            f"ui.visual_review 缺少分端风格/Token/逐维审查必填字段：{', '.join(missing_v2)}（请按 {prompt_hint} 执行产品视觉总监审查）",
            "ui.visual_review",
        )
        return
    _validate_screenshot_observations(ctx, obj.get("screenshot_observations"), reviewed)
    _validate_dimension_and_token_checks(ctx, obj)
