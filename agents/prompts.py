"""Read the versioned role templates; language is part of every cache key."""

from functools import lru_cache
from pathlib import Path
import re

from contracts.output_contract import FAULT_KINDS

PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"
ROLES = ("seed", "l1", "l2", "meta", "synthesis")


def filename(stem, language):
    if language not in {"zh", "en"}:
        raise ValueError(f"Unknown prompt language: {language!r}")
    return stem + ("_EN.md" if language == "en" else ".md")


def snapshot(destination, language):
    """Save the six source files actually used by this run."""
    from shutil import copyfile

    destination.mkdir(parents=True)
    for stem in ["fault_kinds", *(role + "_runtime" for role in ROLES)]:
        name = filename(stem, language)
        copyfile(PROMPT_DIR / name, destination / name)


@lru_cache(maxsize=2)
def fault_kind_guide(language="zh"):
    """只读项目内的通用说明；核对类型覆盖，不读取案例或评分结果。"""
    guide = (PROMPT_DIR / filename("fault_kinds", language)).read_text(encoding="utf-8-sig")
    headings = re.findall(r"^### `([a-z_]+)`", guide, re.MULTILINE)
    if len(headings) != len(FAULT_KINDS) or set(headings) != set(FAULT_KINDS):
        raise RuntimeError("fault_kinds.md 必须为 FAULT_KINDS 中的每个类型保留一个 ### `类型名` 标题")
    return guide


@lru_cache(maxsize=2)
def fault_kind_sections(language="zh"):
    parts = re.split(r"(?=^### `[a-z_]+`)", fault_kind_guide(language), flags=re.MULTILINE)
    return {re.match(r"### `([a-z_]+)`", part).group(1): part.split("\n## ")[0].strip()
            for part in parts[1:]}


def fault_kind_summary(language="zh"):
    """每轮保留全部类型及其含义，详细区分方法由调查或审核按需读取。"""
    lines = []
    for name in FAULT_KINDS:
        pattern = r"\*\*Meaning\*\*: *([^\n]+)" if language == "en" else r"\*\*中文含义\*\*：([^\n]+)"
        meaning = re.search(pattern, fault_kind_sections(language)[name])
        if not meaning:
            raise RuntimeError(f"故障类型 {name} 缺少含义定义（{language}）")
        lines.append(f"- `{name}`：{meaning.group(1)}")
    return "\n".join(lines)


@lru_cache(maxsize=12)
def prompt(role, language="zh"):
    """五个角色各用一份运行提示词，综合回查与正式答案共享同一份模板。"""
    prompt_role = "synthesis" if role == "synthesis_lookup" else role
    if prompt_role not in ROLES:
        raise ValueError(f"Unknown role: {role!r}")
    name = filename(prompt_role + "_runtime", language)
    raw = (PROMPT_DIR / name).read_text(encoding="utf-8-sig")
    parts = raw.split("\n---USER---\n")
    if len(parts) != 2 or "{{context}}" not in parts[1]:
        raise RuntimeError(f"{name} 缺少唯一的 ---USER--- 分隔行或 {{context}} 占位")
    options = "\n".join(f"- `{kind}`" for kind in FAULT_KINDS)
    parts[0] = parts[0].replace("{{fault_kind_options}}", options)
    if "{{fault_kind_guide}}" in parts[0]:
        parts[0] = parts[0].replace("{{fault_kind_guide}}", fault_kind_summary(language))
    return parts
