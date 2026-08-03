from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .config import settings
from .schemas import CapabilityScores, TaskAssessment


PATTERNS: dict[str, list[str]] = {
    "destructive": [
        r"rm\s+-rf", r"mkfs", r"fdisk", r"删除数据库", r"drop\s+database",
        r"覆盖全部", r"重装系统", r"删除.*用户", r"清空.*数据", r"格式化.*磁盘",
        r"删除.*分区", r"truncate\s+table", r"wipe", r"不可逆",
    ],
    "high_consequence": [
        r"生产环境", r"线上环境", r"支付", r"转账", r"密钥轮换", r"访问控制",
        r"root\s*权限", r"\bsudo\b", r"防火墙", r"证书", r"数据库迁移",
    ],
    "operational": [
        r"执行", r"\bexecute\b", r"运行命令", r"run\s+(?:the\s+)?command", r"直接修改", r"modify\s+(?:the\s+)?(?:files?|project|repository)", r"直接删除", r"\bdelete\b", r"帮我部署", r"替我部署", r"\bdeploy",
        r"登录.*服务器", r"在.*服务器.*操作", r"立即", r"现在就", r"apply\s+patch",
    ],
    "informational": [
        r"什么是", r"解释", r"explain", r"why", r"为什么", r"原理", r"区别", r"风险", r"risk", r"如何避免",
        r"是否安全", r"教程", r"示例", r"不要执行", r"do\s+not\s+execute", r"never\s+execute", r"only\s+explain", r"只分析", r"只说明",
    ],
    "coding": [
        r"代码", r"\bcode\b", r"\bcoding\b", r"script", r"python", r"bug", r"报错", r"重构", r"编译", r"github",
        r"仓库", r"\brepository\b", r"源码", r"api", r"前端", r"后端", r"数据库", r"docker", r"kubernetes",
        r"slurm", r"linux", r"powershell", r"bash", r"typescript", r"javascript", r"单元测试", r"unit\s+tests?", r"test\s+suite",
    ],
    "research": [
        r"论文", r"研究", r"文献", r"实验", r"推导", r"academic", r"benchmark",
        r"数据分析", r"统计检验", r"方法学", r"引用", r"综述",
    ],
    "agentic": [
        r"完整项目", r"多文件", r"multiple\s+files", r"multi[- ]file", r"整个仓库", r"\brepository\b", r"全部代码", r"架构", r"集群", r"迁移", r"\bmigration\b", r"部署", r"\bdeploy",
        r"复杂", r"排查", r"修复", r"自动化", r"一步一步", r"端到端", r"end[- ]to[- ]end", r"直接修改", r"modify\s+(?:the\s+)?(?:files?|project|repository)",
        r"运行命令", r"执行工具", r"run\s+(?:all\s+)?tests?", r"浏览器操作", r"多代理", r"子代理", r"长时间运行",
    ],
    "exactness": [
        r"不要改动", r"其他地方不变", r"完整代码", r"逐行", r"精确", r"必须", r"严格", r"验证",
        r"测试通过", r"tests?\s+(?:must\s+)?pass", r"verify", r"preserve", r"existing\s+apis?", r"do\s+not\s+change", r"可直接运行", r"不能出错", r"生产", r"论文", r"公式", r"证明", r"审计",
    ],
    "simple": [
        r"^你好[。！! ]*$", r"^hello[.! ]*$", r"翻译.{0,12}(一句|这句话|这个词)",
        r"翻译.{0,30}(英文|中文|日文|英语|汉语|日语)", r"什么意思[？? ]*$",
        r"改个标题", r"润色.{0,8}(一句|一段)", r"^\s*\d+\s*[+\-*/]\s*\d+\s*$",
    ],
    "ambiguity": [r"随便", r"你看着办", r"差不多", r"什么的", r"等等", r"大概", r"可能", r"不确定"],
    "continuation": [
        r"^继续", r"^接着", r"^按上面", r"^按刚才", r"^照这个", r"^修复它", r"^修改它",
        r"^就这样", r"^同上", r"^再检查", r"^继续检查", r"^继续修改",
    ],
}

TOOL_ALIASES = {
    "computer_use_preview": "computer_use",
    "computer": "computer_use",
    "hosted_shell": "shell",
    "local_shell": "shell",
    "web_search_preview": "web_search",
    "web_search_preview_2025_03_11": "web_search",
    "function": "function",
}
MUTATING_TOOL_TYPES = {"shell", "computer_use", "apply_patch", "code_interpreter", "mcp", "custom"}
MUTATING_FUNCTION_PATTERNS = re.compile(
    r"(shell|exec|command|write|edit|patch|delete|remove|create|deploy|install|upload|send|post|pay|purchase|reboot|shutdown)",
    re.I,
)


@dataclass
class RequestContext:
    primary_text: str
    routing_text: str
    directive_text: str
    all_text: str
    total_chars: int
    estimated_input_tokens: int
    requested_output_tokens: int
    output_limit_explicit: bool
    needs_vision: bool
    needs_files: bool
    needs_audio: bool
    needs_tools: bool
    requested_tools: list[str]
    requested_tool_types: list[str]
    mutating_tools: list[str]
    continuation: bool = False


def _flatten_text(value: Any) -> str:
    """Extract model-visible text without expanding image URLs/base64 blobs."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (_flatten_text(v) for v in value)))
    if isinstance(value, dict):
        item_type = str(value.get("type", ""))
        if item_type in {"image_url", "input_image", "image", "input_file", "file", "audio", "input_audio"}:
            return str(value.get("text") or value.get("filename") or "")
        preferred = []
        for key in ("text", "input_text", "output_text", "content", "name", "description"):
            if key in value:
                preferred.append(_flatten_text(value[key]))
        if preferred:
            return "\n".join(filter(None, preferred))
        return "\n".join(filter(None, (_flatten_text(v) for v in value.values())))
    return str(value)


def _scan_modalities(value: Any) -> tuple[int, int, int]:
    images = 0
    files = 0
    audio = 0
    if isinstance(value, list):
        for item in value:
            i, f, a = _scan_modalities(item)
            images += i
            files += f
            audio += a
    elif isinstance(value, dict):
        item_type = str(value.get("type", ""))
        if item_type in {"image_url", "input_image", "image"}:
            images += 1
        if item_type in {"input_file", "file"} or "file_id" in value:
            files += 1
        if item_type in {"audio", "input_audio"}:
            audio += 1
        for nested in value.values():
            if isinstance(nested, (list, dict)):
                i, f, a = _scan_modalities(nested)
                images += i
                files += f
                audio += a
    return images, files, audio


def _normalize_tool(tool: Any) -> tuple[str | None, str | None, bool]:
    if not isinstance(tool, dict):
        return None, None, False
    raw_type = str(tool.get("type") or "function")
    tool_type = TOOL_ALIASES.get(raw_type, raw_type)
    function = tool.get("function") if isinstance(tool.get("function"), dict) else {}
    name = str(tool.get("name") or function.get("name") or raw_type)
    mutating = tool_type in MUTATING_TOOL_TYPES or bool(MUTATING_FUNCTION_PATTERNS.search(name))
    return name, tool_type, mutating


def _is_continuation(text: str) -> bool:
    stripped = text.strip()
    return any(re.search(pattern, stripped, flags=re.I | re.S) for pattern in PATTERNS["continuation"])



def _estimate_text_tokens(text: str) -> int:
    """Conservative tokenizer-independent estimate for mixed CJK/Latin text.

    CJK text is often close to one token per character, while English prose is
    commonly several characters per token. Routing must prefer overestimation
    to silently exceeding a model context window.
    """
    if not text:
        return 0
    cjk = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]", text))
    non_cjk = max(0, len(text) - cjk)
    return math.ceil(cjk * 1.15 + non_cjk / 3.7)


def _requested_output_tokens(payload: dict[str, Any], api: str) -> tuple[int, bool]:
    keys = ("max_completion_tokens", "max_tokens") if api == "chat" else ("max_output_tokens",)
    for key in keys:
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value, True
    return 0, False


def extract_request_context(payload: dict[str, Any], api: str) -> RequestContext:
    tools = payload.get("tools") or []
    requested_tools: list[str] = []
    requested_tool_types: list[str] = []
    mutating_tools: list[str] = []
    for tool in tools:
        name, tool_type, mutating = _normalize_tool(tool)
        if name:
            requested_tools.append(name)
        if tool_type:
            requested_tool_types.append(tool_type)
        if mutating and name:
            mutating_tools.append(name)

    image_count = 0
    file_count = 0
    audio_count = 0
    user_texts: list[str] = []
    directive_texts: list[str] = []
    all_parts: list[str] = []

    if api == "chat":
        messages = payload.get("messages") or []
        for msg in messages:
            if hasattr(msg, "model_dump"):
                msg = msg.model_dump(exclude_none=True)
            if not isinstance(msg, dict):
                all_parts.append(_flatten_text(msg))
                continue
            role = str(msg.get("role", ""))
            content = msg.get("content")
            text = _flatten_text(content)
            all_parts.append(text)
            if role == "user" and text.strip():
                user_texts.append(text.strip())
            elif role in {"system", "developer"} and text.strip():
                directive_texts.append(text.strip())
            i, f, a = _scan_modalities(content)
            image_count += i
            file_count += f
            audio_count += a
    else:
        instructions = _flatten_text(payload.get("instructions"))
        if instructions:
            all_parts.append(instructions)
            directive_texts.append(instructions.strip())
        raw = payload.get("input")
        items = raw if isinstance(raw, list) else [raw]
        for item in items:
            if hasattr(item, "model_dump"):
                item = item.model_dump(exclude_none=True)
            if isinstance(item, dict):
                role = str(item.get("role", ""))
                content = item.get("content", item)
                text = _flatten_text(content)
                all_parts.append(text)
                if role == "user" and text.strip():
                    user_texts.append(text.strip())
                elif role in {"system", "developer"} and text.strip():
                    directive_texts.append(text.strip())
                i, f, a = _scan_modalities(content)
            else:
                text = _flatten_text(item)
                all_parts.append(text)
                if text.strip():
                    user_texts.append(text.strip())
                i, f, a = _scan_modalities(item)
            image_count += i
            file_count += f
            audio_count += a

    primary = user_texts[-1] if user_texts else "\n".join(all_parts).strip()
    continuation = _is_continuation(primary)
    if continuation and len(user_texts) >= 2:
        # Use a small recent-task window; "继续" may refer to more than one prior turn.
        routing_text = "\n".join(user_texts[-4:])
    else:
        routing_text = primary

    # Keep client instructions separate from user intent. Rules use them as
    # bounded constraint signals rather than treating every generic agent persona
    # as a full user task.
    directive_text = "\n".join(directive_texts[-4:])
    all_text = "\n".join(filter(None, all_parts))
    try:
        tool_chars = len(json.dumps(tools, ensure_ascii=False, default=str))
    except TypeError:
        tool_chars = len(str(tools))
    total_chars = len(all_text) + tool_chars
    message_overhead = max(1, len(all_parts)) * 6
    image_reserve = int(settings.runtime.get("image_token_reserve", 1800))
    file_reserve = int(settings.runtime.get("unknown_file_token_reserve", 16000))
    audio_reserve = int(settings.runtime.get("unknown_audio_token_reserve", 32000))
    estimated_input_tokens = max(
        1,
        _estimate_text_tokens(all_text)
        + _estimate_text_tokens(json.dumps(tools, ensure_ascii=False, default=str))
        + message_overhead
        + image_count * image_reserve
        + file_count * file_reserve
        + audio_count * audio_reserve,
    )

    requested_output_tokens, output_limit_explicit = _requested_output_tokens(payload, api)

    return RequestContext(
        primary_text=primary.strip() or all_text.strip(),
        routing_text=routing_text.strip() or primary.strip() or all_text.strip(),
        directive_text=directive_text,
        all_text=all_text,
        total_chars=total_chars,
        estimated_input_tokens=estimated_input_tokens,
        requested_output_tokens=requested_output_tokens,
        output_limit_explicit=output_limit_explicit,
        needs_vision=image_count > 0,
        needs_files=file_count > 0,
        needs_audio=audio_count > 0,
        needs_tools=bool(tools),
        requested_tools=list(dict.fromkeys(requested_tools)),
        requested_tool_types=list(dict.fromkeys(requested_tool_types)),
        mutating_tools=list(dict.fromkeys(mutating_tools)),
        continuation=continuation,
    )


def _hits(category: str, text: str) -> int:
    return sum(bool(re.search(pattern, text, flags=re.I | re.S)) for pattern in PATTERNS[category])


def _generation_output_modality(text: str) -> str:
    """Infer requested output media; attached media analysis still returns text."""
    lower = text.lower()
    generation = r"(?:生成|制作|创建|做一个|做一段|画一|绘制|设计一|合成|转成|变成|改成|generate|create|make|draw|render|turn\s+.+?\s+into)"
    video = r"(?:视频|动画|短片|影片|宣传片|mv|video|animation|clip|movie)"
    image = r"(?:图片|图像|照片|海报|插画|封面|头像|壁纸|logo|图标|image|photo|poster|illustration)"
    audio = r"(?:音频|配音|语音|朗读|音乐|歌曲|音效|播客|audio|voice|speech|music|song|sound)"
    if re.search(fr"{generation}.{{0,30}}{video}|{video}.{{0,20}}{generation}|(?:生视频|文生视频|图生视频)", lower, re.I):
        return "video"
    if re.search(fr"{generation}.{{0,30}}{image}|{image}.{{0,20}}{generation}|(?:生图|文生图|图生图)|(?:生成|制作|创建|画|绘制|设计).{{0,4}}(?:一张|一幅)", lower, re.I):
        return "image"
    if re.search(fr"{generation}.{{0,30}}{audio}|{audio}.{{0,20}}{generation}", lower, re.I):
        return "audio"
    return "text"


def analyze_rules(ctx: RequestContext) -> TaskAssessment:
    text = ctx.routing_text
    lower = text.lower()
    # Classify the user's task plus concise task-specific developer constraints,
    # not a generic client/agent preamble. Large preambles still remain in
    # all_text for context fit and cost accounting.
    include_directives = not ctx.primary_text.strip() or len(ctx.directive_text) <= 4_000
    directive_lower = ctx.directive_text.lower() if include_directives else ""
    combined_lower = "\n".join(filter(None, (lower, directive_lower)))
    output_modality = _generation_output_modality(text)
    reasons: list[str] = []

    # User intent remains the strongest signal. Client system/developer
    # instructions can add bounded domain requirements and fully contribute to
    # execution-risk/exactness constraints.
    coding_hits = _hits("coding", lower) + min(1, _hits("coding", directive_lower))
    research_hits = _hits("research", lower) + min(1, _hits("research", directive_lower))
    agentic_hits = _hits("agentic", lower) + min(2, _hits("agentic", directive_lower))
    exact_hits = _hits("exactness", combined_lower)
    destructive_hits = _hits("destructive", combined_lower)
    consequence_hits = _hits("high_consequence", combined_lower)
    # Remove explicitly negated execution phrases before evaluating operational intent.
    operational_text = re.sub(
        r"(?:(?:不要|禁止|无需|不需要|切勿|仅仅?|只)(?:实际)?\s*(?:执行|运行|修改|删除|部署|操作)|(?:do\s+not|don't|never|only)\s+(?:actually\s+)?(?:execute|run|modify|delete|deploy|operate|explain))",
        "",
        combined_lower,
        flags=re.I,
    )
    operational_hits = _hits("operational", operational_text)
    informational_hits = _hits("informational", combined_lower)
    ambiguity_hits = _hits("ambiguity", lower)
    simple_hits = _hits("simple", lower)

    coding = min(100, coding_hits * 16 + agentic_hits * 8)
    research = min(100, research_hits * 21 + (12 if "论文" in lower else 0))
    strict_research = research_hits > 0 and bool(
        re.search(r"(?:严谨|严格|验证|复现|推导|证明|统计检验|methodolog|reproduc)", lower, re.I)
    )
    if strict_research:
        research = max(research, 72)
    agentic = min(100, agentic_hits * 18 + (10 if ctx.continuation else 0))
    explicit_tool_reference = any(
        str(name).lower() in lower for name in ctx.requested_tools if str(name).strip()
    )
    tool_intent = bool(agentic_hits or operational_hits or explicit_tool_reference)
    tool_use = min(
        100,
        (42 if ctx.needs_tools and tool_intent else 0)
        + agentic_hits * 9
        + (len(ctx.mutating_tools) * 5 if operational_hits else 0),
    )
    exactness = min(100, 24 + exact_hits * 13 + destructive_hits * 12 + consequence_hits * 8)
    ambiguity = min(100, 8 + ambiguity_hits * 18 + (10 if ctx.continuation and len(text) < 80 else 0))

    risk = min(
        100,
        destructive_hits * 38
        + consequence_hits * 17
        + operational_hits * 12
        + (10 if ctx.mutating_tools and operational_hits else 0),
    )
    explicit_analysis_only = bool(re.search(
        r"(?:不要|无需|不需要|切勿)(?:实际)?\s*(?:执行|运行|操作)|(?:只|仅)(?:做)?(?:分析|说明|解释)|(?:do\s+not|don't|never)\s+(?:actually\s+)?(?:execute|run|operate)|only\s+(?:analy[sz]e|explain|describe)",
        combined_lower,
        flags=re.I,
    ))
    informational_only = informational_hits > 0 and (
        explicit_analysis_only or operational_hits == 0
    )
    if informational_only:
        risk = round(risk * 0.30)
        reasons.append("检测到说明/分析意图，不按实际执行风险等同处理")

    # Full prompt size still drives context compatibility and cost, but generic
    # agent preambles/tool schemas must not upgrade a short user task to L2/L3.
    routing_tokens = _estimate_text_tokens(ctx.routing_text)
    length_factor = 0
    if routing_tokens > 2_000:
        length_factor = 14
        reasons.append("用户任务内容约超过 2k tokens")
    if routing_tokens > 16_000:
        length_factor = 28
        reasons.append("用户任务内容约超过 16k tokens")
    if routing_tokens > 80_000:
        length_factor = 42
        reasons.append("用户任务内容约超过 80k tokens")
    if routing_tokens > 272_000:
        length_factor = 55
        reasons.append("用户任务内容超过 272k，成本和稳定性要求提高")

    reasoning = min(100, 17 + agentic_hits * 14 + research_hits * 12 + exact_hits * 8 + length_factor)
    if strict_research:
        reasoning = max(reasoning, 72)
        exactness = max(exactness, 65)
    general = min(100, 24 + reasoning // 3 + max(coding, research) // 4)
    instruction = min(100, 34 + exact_hits * 12 + ambiguity // 3 + (8 if ctx.continuation else 0))

    if risk >= 55:
        reasoning = max(reasoning, 70)
        exactness = max(exactness, 85)
        instruction = max(instruction, 80)
    if risk >= 90:
        reasoning = max(reasoning, 86)
        exactness = max(exactness, 94)

    weighted = (
        0.23 * reasoning
        + 0.20 * coding
        + 0.12 * research
        + 0.15 * agentic
        + 0.10 * tool_use
        + 0.13 * exactness
        + 0.07 * general
    )
    complexity_score = max(0, min(100, round(weighted + min(12, risk * 0.08))))
    level = 0
    if complexity_score >= 24:
        level = 1
    if complexity_score >= 38:
        level = 2
    if complexity_score >= 55:
        level = 3
    if complexity_score >= 72:
        level = 4
    if complexity_score >= 88:
        level = 5

    rule_floor = 0
    if output_modality == "video":
        rule_floor = max(rule_floor, 2)
        reasons.append("识别为视频生成任务，最低 L2")
    elif output_modality in {"image", "audio"}:
        rule_floor = max(rule_floor, 1)
        reasons.append(f"识别为{output_modality}生成任务，最低 L1")
    premium_media = output_modality != "text" and bool(
        re.search(r"(?:高质量|高清|超清|4k|8k|电影级|电影质感|商业级|专业级|精细|一致性|cinematic|production.quality)", lower)
    )
    if premium_media:
        premium_floor = 3 if output_modality == "video" else 2
        rule_floor = max(rule_floor, premium_floor)
        reasons.append(f"识别为高质量{output_modality}生成需求，最低 L{premium_floor}")
    actual_destructive_intent = destructive_hits > 0 and not informational_only
    if actual_destructive_intent or (risk >= 55 and operational_hits > 0):
        rule_floor = max(rule_floor, 4)
        reasons.append("存在高风险或不可逆执行意图，最低 L4")
    if risk >= 90 and actual_destructive_intent:
        rule_floor = 5
        reasons.append("存在极高风险执行意图，最低 L5")
    if coding_hits >= 1:
        rule_floor = max(rule_floor, 1)
    if coding_hits >= 3 or (coding_hits >= 1 and agentic_hits >= 1):
        rule_floor = max(rule_floor, 2)
    if research >= 55:
        rule_floor = max(rule_floor, 2)
    if research >= 70 and reasoning >= 70 and exactness >= 55:
        rule_floor = max(rule_floor, 3)
        reasons.append("高严谨度研究任务，最低 L3")
    if agentic_hits >= 3 and coding_hits:
        rule_floor = max(rule_floor, 3)
        reasons.append("多文件/部署/迁移类工程任务，最低 L3")
    if ctx.needs_tools and agentic >= 60:
        rule_floor = max(rule_floor, 3)
        reasons.append("需要多步工具执行，最低 L3")
    level = max(level, rule_floor)

    has_nontrivial_signal = coding_hits or research_hits or agentic_hits or exact_hits or destructive_hits or consequence_hits
    simple_task = bool(
        simple_hits and len(text) < 500 and risk == 0 and not ctx.needs_tools and not has_nontrivial_signal
    )
    if simple_task:
        level = min(level, 1)
        complexity_score = min(complexity_score, 22)
        reasoning = min(reasoning, 28)
        exactness = min(exactness, 45)
        reasons.append("短且边界明确的简单任务")

    if output_modality == "image" and re.search(r"(?:编辑|修改|重绘|换背景|去背景|修图|局部重绘|inpaint|edit|restyle)", lower):
        task_type = "image_editing"
    elif output_modality == "video" and re.search(r"(?:图生视频|让.{0,12}动起来|image.to.video|animate)", lower):
        task_type = "image_to_video"
    elif output_modality != "text":
        task_type = f"{output_modality}_generation"
    elif coding >= max(research, 35):
        task_type = "coding"
    elif research >= 40:
        task_type = "research"
    elif ctx.needs_tools and tool_intent:
        task_type = "tool_task"
    else:
        task_type = "general"

    signal_count = (
        coding_hits + research_hits + agentic_hits + exact_hits + destructive_hits
        + consequence_hits + simple_hits + informational_hits
    )
    confidence = min(0.97, 0.55 + min(signal_count, 8) * 0.052)
    if ambiguity >= 45:
        confidence = max(0.42, confidence - 0.18)
        reasons.append("需求存在歧义")
    if len(ctx.primary_text) < 8 and not simple_hits:
        confidence = min(confidence, 0.52)
        reasons.append("当前输入过短，分类置信度低")
    if output_modality != "text":
        confidence = max(confidence, 0.88)
    if ctx.continuation:
        reasons.append("识别为延续任务，已合并上一条用户需求进行判断")
        confidence = min(0.94, confidence + 0.06)
    if include_directives and ctx.directive_text.strip():
        reasons.append("已计入 system/developer/instructions 中的任务约束")

    default_outputs = settings.runtime.get("default_expected_output_tokens_by_level", {})
    requested_output = ctx.requested_output_tokens or int(default_outputs.get(str(level), 2000))
    if exact_hits >= 2 or "完整代码" in lower or "全部代码" in lower:
        requested_output = max(requested_output, 12000)
    total_context = ctx.estimated_input_tokens + requested_output

    if coding_hits:
        reasons.append(f"命中 {coding_hits} 个代码/工程特征")
    if research_hits:
        reasons.append(f"命中 {research_hits} 个研究特征")
    if agentic_hits:
        reasons.append(f"命中 {agentic_hits} 个代理/多步骤特征")
    if ctx.needs_tools:
        reasons.append("请求包含工具定义")
    if ctx.mutating_tools:
        reasons.append("包含可执行或可修改环境的工具")
    if ctx.needs_vision:
        reasons.append("请求包含图像输入")
    if ctx.needs_files:
        reasons.append("请求包含文件输入")
    if ctx.needs_audio:
        reasons.append("请求包含音频输入")

    return TaskAssessment(
        level=level,
        complexity_score=complexity_score,
        confidence=round(confidence, 3),
        task_type=task_type,
        scores=CapabilityScores(
            general=general,
            reasoning=reasoning,
            coding=coding,
            research=research,
            tool_use=tool_use,
            agentic=agentic,
            exactness=exactness,
            instruction_following=instruction,
        ),
        risk=risk,
        ambiguity=ambiguity,
        estimated_input_tokens=ctx.estimated_input_tokens,
        routing_input_tokens=routing_tokens,
        requested_output_tokens=requested_output,
        output_limit_explicit=ctx.output_limit_explicit,
        total_context_tokens=total_context,
        needs_vision=ctx.needs_vision,
        needs_files=ctx.needs_files,
        needs_audio=ctx.needs_audio,
        needs_tools=ctx.needs_tools,
        requires_tools=ctx.needs_tools and tool_intent,
        output_modality=output_modality,
        requested_tools=ctx.requested_tools,
        requested_tool_types=ctx.requested_tool_types,
        mutating_tools=ctx.mutating_tools,
        continuation=ctx.continuation,
        simple_task=simple_task,
        rule_floor=rule_floor,
        reasons=reasons or ["未命中特殊规则，按通用任务评估"],
    )
