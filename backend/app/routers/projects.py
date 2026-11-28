"""项目（含故事圣经）与角色的 CRUD。"""
import json
import logging
import re
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlmodel import Session, select

from app.db import engine, get_session
from app.llm import client, prompts
from app.models import (
    Chapter, Character, CharacterDesign, CharacterRefImage, OutlineNode,
    PlotDecision, PlotThread, Project,
)
from app.schemas import (
    BibleAutofillRequest, BibleFromSynopsisRequest, CharacterCreate, CharacterUpdate,
    ProjectCreate, ProjectUpdate, SettingsUpdate, SynopsisGenerateRequest,
)
from app.services.app_settings import get_dianwen, save_dianwen
from app.services.generation import _extract_json

router = APIRouter(prefix="/api", tags=["projects"])
logger = logging.getLogger(__name__)
_log_path = Path(__file__).resolve().parents[2] / "logs" / "synopsis.log"
_log_path.parent.mkdir(exist_ok=True)
if not any(getattr(handler, "baseFilename", "") == str(_log_path) for handler in logger.handlers):
    _file_handler = logging.FileHandler(_log_path, encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(_file_handler)
    logger.setLevel(logging.INFO)


# ---------------- Projects ----------------
@router.get("/settings")
def read_settings(session: Session = Depends(get_session)):
    return {"dianwen": get_dianwen(session)}


@router.patch("/settings")
def update_settings(body: SettingsUpdate, session: Session = Depends(get_session)):
    if body.dianwen is not None:
        save_dianwen(session, body.dianwen)
    return {"dianwen": get_dianwen(session)}


@router.get("/projects")
def list_projects(session: Session = Depends(get_session)):
    return session.exec(select(Project).order_by(Project.updated_at.desc())).all()


@router.post("/projects")
def create_project(body: ProjectCreate, session: Session = Depends(get_session)):
    project = Project(**body.model_dump())
    session.add(project)
    session.commit()
    session.refresh(project)
    return project


@router.get("/projects/{project_id}")
def get_project(project_id: int, session: Session = Depends(get_session)):
    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    return project


@router.patch("/projects/{project_id}")
def update_project(project_id: int, body: ProjectUpdate,
                   session: Session = Depends(get_session)):
    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(project, k, v)
    # 开头思路、人数和全文概述是边写边存的草稿，不把作品顶到列表最前。
    if set(data) - {"opening_idea", "core_character_count", "full_synopsis"}:
        project.updated_at = datetime.utcnow()
    session.add(project)
    session.commit()
    session.refresh(project)
    return project


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip()


@router.post("/projects/{project_id}/bible/autofill")
async def autofill_bible(project_id: int, body: BibleAutofillRequest,
                         session: Session = Depends(get_session)):
    """用开头思路填充故事圣经和角色档案。生成时参考癫文宝经。"""
    idea = (body.idea or "").strip()
    if not idea:
        raise HTTPException(400, "请先写下开头思路")

    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")

    existing = session.exec(
        select(Character).where(Character.project_id == project_id)
    ).all()
    has_bible = any(
        (getattr(project, key) or "").strip()
        for key in ("premise", "mood", "style", "world_rules")
    )
    if (has_bible or existing) and not body.replace:
        raise HTTPException(
            409, "已有故事圣经或角色档案。确认后将覆盖这些内容，并删除现有角色的形象设定。"
        )

    dianwen = prompts.resolve_dianwen(None, get_dianwen(session))
    count = body.core_character_count if body.core_character_count and body.core_character_count > 0 else 17
    msgs = prompts.build_bible_fill_prompt(idea, project.title, dianwen, count)
    try:
        # 推理模型会先消耗大量 token；人数多时再抬高上限，避免角色列表被截断。
        raw = await client.chat(msgs, temperature=0.8, max_tokens=min(32768, 8192 + count * 1200))
    except client.LLMError as e:
        raise HTTPException(502, str(e)) from e

    parsed = _extract_json(raw)
    if not isinstance(parsed, dict):
        logger.error("自动填充故事圣经的模型输出无法解析：%s", raw[:1000])
        raise HTTPException(502, "模型未返回可用的故事圣经，请再试一次")

    premise = _as_text(parsed.get("premise"))
    mood = _as_text(parsed.get("mood"))
    style = _as_text(parsed.get("style"))
    world_rules = _as_text(parsed.get("world_rules"))
    if not premise:
        raise HTTPException(502, "模型未写好故事背景，请换个开头思路再试")

    new_characters: list[Character] = []
    for item in parsed.get("characters") or []:
        if not isinstance(item, dict):
            continue
        name = _as_text(item.get("name"))
        if not name:
            continue
        new_characters.append(Character(
            project_id=project_id,
            name=name,
            role=_as_text(item.get("role")),
            description=_as_text(item.get("description")),
        ))
    if not new_characters:
        raise HTTPException(502, "模型未返回有效角色")

    project.premise = premise
    project.mood = mood
    project.style = style
    project.world_rules = world_rules
    new_title = _as_text(parsed.get("title"))
    if new_title and project.title.strip() in ("", "未命名作品"):
        project.title = new_title
    project.updated_at = datetime.utcnow()

    char_ids = [c.id for c in existing]
    if char_ids:
        for model in (CharacterRefImage, CharacterDesign):
            for row in session.exec(
                select(model).where(model.character_id.in_(char_ids))
            ).all():
                session.delete(row)
        for ch in existing:
            session.delete(ch)
        session.commit()

    session.add(project)
    for ch in new_characters:
        session.add(ch)
    session.commit()
    session.refresh(project)
    for ch in new_characters:
        session.refresh(ch)
    return {"project": project, "characters": new_characters}


def _clean_prose(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    return t


def _characters_from_json(project_id: int, items) -> list[Character]:
    found: list[Character] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = _as_text(item.get("name"))
        if not name:
            continue
        found.append(Character(
            project_id=project_id,
            name=name,
            role=_as_text(item.get("role")),
            description=_as_text(item.get("description")),
        ))
    return found


def _delete_characters(session: Session, existing: list[Character]) -> None:
    char_ids = [c.id for c in existing]
    if not char_ids:
        return
    for model in (CharacterRefImage, CharacterDesign):
        for row in session.exec(select(model).where(model.character_id.in_(char_ids))).all():
            session.delete(row)
    for ch in existing:
        session.delete(ch)
    session.commit()


_NO_THINKING = {"thinking": {"type": "disabled"}}
VERBOSITY_MAX = 2


_SPEECH_RE = re.compile(
    r"(?:说|道|问|喊|笑道|回答|开口)[：:]|[“「\"][^”」\"]{6,}[”」\"]"
)


_PROSE_RE = re.compile(
    r"觉得|心想|心中|倒在|化作|化为光|抱起|抱住|握住|握紧|低声|轻声|没有回答|"
    r"久久|眼眶|泪水|点了点头|摇了摇头|叹了口气|笑了笑|望着|看着她|看着他|一脚踩"
)


def _too_scenic(text: str) -> bool:
    if _SPEECH_RE.search(text):
        return True
    return sum(text.count(ch) for ch in "“”「」\"") >= 2


def _prose_hits(text: str) -> int:
    return len(_PROSE_RE.findall(text or ""))


def _reads_like_novel(text: str) -> bool:
    """没有引号也会写成正文：觉得、倒在、抱起、低声说、化为光。"""
    if _too_scenic(text):
        return True
    hits = _prose_hits(text)
    length = len(text or "")
    if length < 400:
        return hits >= 1
    if length < 2000:
        return hits >= 2
    return hits >= 4


def _strip_quotes(text: str) -> str:
    """去掉引号。像对白的内容删掉，短专名只去掉引号本身。"""

    def _repl(match: re.Match) -> str:
        inner = match.group(1).strip()
        if re.search(r"[我你吗呢吧啊。！？，]", inner) or len(inner) > 12:
            return ""
        return inner

    text = re.sub(r"[“「\"]([^”」\"]*)[”」\"]", _repl, text)
    text = re.sub(r"(说|道|问|喊|笑道|回答|开口)[：:]\s*", "", text)
    text = re.sub(r"[，、]{2,}", "，", text)
    text = re.sub(r"。{2,}", "。", text)
    return text.strip()


async def _restyle_one(text: str) -> str:
    messages = prompts.build_synopsis_restyle_prompt(text)
    raw = await client.chat(messages, temperature=0.2, max_tokens=12288, extra=_NO_THINKING)
    restyled = _clean_prose(raw)
    if len(restyled) < 200:
        return text
    return restyled


def _synopsis_chunks(text: str, limit: int = 1800) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n+", text) if part.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paragraphs:
        if buf and len(buf) + len(para) > limit:
            chunks.append(buf)
            buf = para
        else:
            buf = f"{buf}\n{para}".strip()
    if buf:
        chunks.append(buf)
    return chunks or [text]


async def _restyle_synopsis(text: str) -> str:
    if not _too_scenic(text):
        return text
    parts = []
    for chunk in _synopsis_chunks(text):
        part = await _restyle_one(chunk)
        if _too_scenic(part):
            part = await _restyle_one(part)
        parts.append(_strip_quotes(part) if _too_scenic(part) else part)
    return "\n".join(parts).strip()


async def _write_long_synopsis(idea: str, title: str, dianwen: str, restyle: bool = True) -> str:
    messages = prompts.build_full_synopsis_prompt(idea, title, dianwen)
    raw = await client.chat(
        messages, temperature=0.4, max_tokens=24576, extra=_NO_THINKING,
    )
    text = _clean_prose(raw)
    for _ in range(3):
        if len(text) >= prompts.SYNOPSIS_MIN_CHARS:
            break
        room = prompts.SYNOPSIS_MAX_CHARS - len(text)
        if room < 400:
            break
        need = prompts.SYNOPSIS_MIN_CHARS - len(text)
        follow = prompts.build_synopsis_continue_prompt(text, need, room)
        more = _clean_prose(await client.chat(
            follow, temperature=0.5, max_tokens=min(16384, max(room * 2, 2048)),
            extra=_NO_THINKING,
        ))
        if len(more) < 200:
            break
        text = text.rstrip() + "\n" + more
    if restyle and _too_scenic(text):
        text = _strip_quotes(await _restyle_synopsis(text))
    return text.strip()


def synopsis_mark(text: str) -> str:
    """和前端同一套 32 位滚动哈希，用来判断概述有没有被改过。"""
    value = 0
    for ch in (text or "").strip():
        value = (value * 31 + ord(ch)) & 0xFFFFFFFF
    return format(value, "x")


def _synopsis_cache_key(idea: str, title: str, dianwen: str) -> str:
    return f"{idea.strip()}\n{(title or '').strip()}\n{(dianwen or '').strip()}"


def _clamp_score(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, min(10, number))


def _normalize_score(parsed: dict, rules: list[str], text: str) -> dict:
    verbosity = parsed.get("verbosity") if isinstance(parsed, dict) else None
    if not isinstance(verbosity, dict):
        verbosity = {}
    score = _clamp_score(verbosity.get("score"))
    note = _as_text(verbosity.get("note"))[:200]
    if _too_scenic(text):
        score = 7 if score is None else max(score, 7)
        if "对白" not in note and "引号" not in note:
            note = (note + " 文中仍有对白或引号。").strip()
    if score is None:
        score = 0
        note = note or "这次没评上啰嗦程度。"
    by_index = {}
    raw_rules = parsed.get("rules") if isinstance(parsed, dict) else None
    if isinstance(raw_rules, list):
        for item in raw_rules:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index") or 0)
            except (TypeError, ValueError):
                continue
            by_index[index] = item
    scored_rules = []
    for index, rule in enumerate(rules, 1):
        item = by_index.get(index, {})
        rule_score = _clamp_score(item.get("score"))
        rule_note = _as_text(item.get("note"))[:160] or "这次没评上。"
        scored_rules.append({
            "index": index,
            "rule": rule,
            "score": rule_score,
            "note": rule_note,
        })
    return {
        "mark": synopsis_mark(text),
        "verbosity": {"score": score, "note": note or "未说明"},
        "rules": scored_rules,
    }


async def _score_synopsis(text: str, dianwen: str) -> str:
    rules = prompts.split_dianwen_rules(dianwen)
    messages = prompts.build_synopsis_score_prompt(text, rules)
    parsed = None
    last_raw = ""
    try:
        for _ in range(2):
            last_raw = await client.chat(
                messages, temperature=0.2, max_tokens=4096, extra=_NO_THINKING,
            )
            candidate = _extract_json(last_raw)
            if isinstance(candidate, dict):
                parsed = candidate
                if isinstance(candidate.get("rules"), list) or not rules:
                    break
    except client.LLMError as e:
        logger.error("全文概述评分失败：%s", e)
    if parsed is None:
        logger.error("全文概述评分无法解析：%s", last_raw[:800])
        parsed = {}
    return json.dumps(_normalize_score(parsed, rules, text), ensure_ascii=False)


def _verbosity_of(score_json: str) -> int:
    try:
        data = json.loads(score_json or "")
    except json.JSONDecodeError:
        return 10
    verbosity = data.get("verbosity") if isinstance(data, dict) else None
    if not isinstance(verbosity, dict):
        return 10
    score = _clamp_score(verbosity.get("score"))
    return 10 if score is None else score


async def _spare_synopsis(text: str, score: int, limit: int = 1400, harder: bool = False) -> str:
    """整篇改写，把啰嗦分往下压，并保住各阶段的情节。"""
    if len(text) <= 12000:
        messages = prompts.build_synopsis_spare_prompt(text, score, harder)
        raw = await client.chat(messages, temperature=0.1, max_tokens=16384, extra=_NO_THINKING)
        whole = _clean_prose(raw)
        if len(whole) >= 1000:
            return _strip_quotes(whole) if _too_scenic(whole) else whole
    parts = []
    for chunk in _synopsis_chunks(text, limit):
        messages = prompts.build_synopsis_spare_prompt(chunk, score, harder)
        raw = await client.chat(messages, temperature=0.1, max_tokens=8192, extra=_NO_THINKING)
        part = _clean_prose(raw)
        if len(part) < 80:
            part = chunk
        if _too_scenic(part):
            part = _strip_quotes(part)
        parts.append(part)
    return "\n".join(parts).strip()


async def _prefer_long_enough(text: str, score_json: str, source: str, dianwen: str) -> tuple[str, str]:
    """低分稿太短时补回阶段。补长后啰嗦分升高，就留短的。"""
    if len(text) >= 7000 or len(source) < 7000:
        return text, score_json
    messages = prompts.build_synopsis_expand_prompt(text, source)
    raw = await client.chat(messages, temperature=0.2, max_tokens=16384, extra=_NO_THINKING)
    expanded = _clean_prose(raw)
    if len(expanded) < len(text) + 500:
        return text, score_json
    if _too_scenic(expanded):
        expanded = _strip_quotes(expanded)
    expanded_json = await _score_synopsis(expanded, dianwen)
    expanded_score = _verbosity_of(expanded_json)
    if expanded_score <= VERBOSITY_MAX:
        return expanded, expanded_json
    logger.info("[synopsis] 补长后啰嗦分 %s，仍用较短的低分稿", expanded_score)
    return text, score_json


def _prefer_chunk(first: str, second: str, floor: int) -> str:
    """优先留下不像正文、并且写够字数的那一版。"""
    if len((second or "").strip()) < 20:
        return first

    def rank(text: str) -> tuple[int, int, int, int]:
        return (
            1 if _reads_like_novel(text) else 0,
            _prose_hits(text),
            1 if len(text) < floor else 0,
            -len(text),
        )

    return second if rank(second) < rank(first) else first


async def _until_spare(text: str, dianwen: str) -> tuple[str, str]:
    """整理到 8000–10000 字，并且啰嗦分不超过 2。正文句式先换成决定和信息差。"""
    if _length_ok(text) and not _reads_like_novel(text):
        score_json = await _score_synopsis(text, dianwen)
        if _verbosity_of(score_json) <= VERBOSITY_MAX:
            return text, score_json
        logger.info(
            "[synopsis] 初稿 %s 字，啰嗦分 %s，按决定句重写",
            len(text), _verbosity_of(score_json),
        )
    else:
        logger.info(
            "[synopsis] 初稿 %s 字，正文痕迹 %s，按决定句重写",
            len((text or "").strip()), _prose_hits(text),
        )
    rewritten = _fit_length(await _rewrite_keeping_length(text, harder=True))
    score_json = await _score_synopsis(rewritten, dianwen)
    if _accepted(rewritten, score_json):
        return rewritten, score_json
    if _verbosity_of(score_json) <= VERBOSITY_MAX and len(rewritten) > prompts.SYNOPSIS_MAX_CHARS:
        fitted = _fit_length(rewritten)
        logger.info(
            "[synopsis] %s 字裁到 %s 字，啰嗦分 %s 已合格，不再整篇重写",
            len(rewritten), len(fitted), _verbosity_of(score_json),
        )
        try:
            data = json.loads(score_json)
            data["mark"] = synopsis_mark(fitted)
            score_json = json.dumps(data, ensure_ascii=False)
        except json.JSONDecodeError:
            pass
        return fitted, score_json
    logger.info(
        "[synopsis] 第一轮 %s 字，啰嗦分 %s，正文痕迹 %s，再压一轮",
        len(rewritten), _verbosity_of(score_json), _prose_hits(rewritten),
    )
    rewritten = _fit_length(await _rewrite_keeping_length(rewritten or text, harder=True))
    score_json = await _score_synopsis(rewritten, dianwen)
    return rewritten, score_json


async def _produce_scored_synopsis(idea: str, title: str, dianwen: str) -> tuple[str, str]:
    text = await _write_long_synopsis(idea, title, dianwen, restyle=False)
    if len(text) < 1000:
        return text, ""
    return await _until_spare(text, dianwen)


def _length_ok(text: str) -> bool:
    n = len((text or "").strip())
    return prompts.SYNOPSIS_MIN_CHARS <= n <= prompts.SYNOPSIS_MAX_CHARS


def _accepted(text: str, score_json: str) -> bool:
    return _length_ok(text) and _verbosity_of(score_json) <= VERBOSITY_MAX


def _clip_to_ceiling(part: str, ceiling: int, floor: int) -> str:
    """模型写超上限时，按句裁到上限内，尽量不要裁到下限以下。"""
    part = (part or "").strip()
    if ceiling < 1 or len(part) <= ceiling:
        return part
    pieces = re.findall(r"[^。！？]+[。！？]?", part)
    kept: list[str] = []
    total = 0
    for piece in pieces:
        if total >= floor and total + len(piece) > ceiling:
            break
        if not kept and len(piece) > ceiling:
            cut = piece[:ceiling]
            end = max(cut.rfind("，"), cut.rfind("、"), cut.rfind("；"))
            kept.append(cut[: end + 1] if end >= 40 else cut)
            break
        kept.append(piece)
        total += len(piece)
    clipped = "".join(kept).strip()
    if len(clipped) > ceiling:
        clipped = clipped[:ceiling]
        end = max(clipped.rfind("。"), clipped.rfind("！"), clipped.rfind("？"), clipped.rfind("，"))
        if end >= min(floor, ceiling // 2):
            clipped = clipped[: end + 1]
    return clipped or part[:ceiling]


def _fit_length(text: str) -> str:
    """全文超过 10000 字时，删掉结尾之前最长的句子，直到落进范围。"""
    text = (text or "").strip()
    limit = prompts.SYNOPSIS_MAX_CHARS
    floor = prompts.SYNOPSIS_MIN_CHARS
    if len(text) <= limit:
        return text
    pieces = re.findall(r"[^。！？]+[。！？]?", text)
    while len("".join(pieces)) > limit and len(pieces) > 6:
        body = "".join(pieces)
        protect_from = max(0, len(body) - 800)
        best_i = None
        best_len = 0
        cursor = 0
        for index, piece in enumerate(pieces[:-2]):
            cursor_end = cursor + len(piece)
            if index > 0 and cursor_end <= protect_from and len(piece) > best_len:
                if len(body) - len(piece) >= floor:
                    best_i = index
                    best_len = len(piece)
            cursor = cursor_end
        if best_i is None:
            break
        pieces.pop(best_i)
    result = "".join(pieces).strip()
    if len(result) > limit:
        result = result[:limit]
        end = max(result.rfind("。"), result.rfind("！"), result.rfind("？"))
        if end >= floor:
            result = result[: end + 1]
    return result


async def _rewrite_chunk(
    chunk: str, floor: int, ceiling: int, harder: bool = False, facts: str = "",
) -> str:
    messages = prompts.build_synopsis_chunk_prompt(chunk, floor, ceiling, harder, facts)
    raw = await client.chat(messages, temperature=0.2, max_tokens=8192, extra=_NO_THINKING)
    part = _clean_prose(raw)
    if _too_scenic(part):
        part = _strip_quotes(part)
    if len(part) < floor or _reads_like_novel(part):
        messages = prompts.build_synopsis_chunk_prompt(chunk, floor, ceiling, True, facts)
        raw = await client.chat(messages, temperature=0.2, max_tokens=8192, extra=_NO_THINKING)
        retry = _clean_prose(raw)
        if _too_scenic(retry):
            retry = _strip_quotes(retry)
        part = _prefer_chunk(part, retry, floor)
    return _clip_to_ceiling(part, ceiling, floor).strip()


async def _balance_to_range(parts: list[str], sources: list[str]) -> str:
    """总字数不在 8000 到 10000 时，只改最短或最长的一段。"""
    for _ in range(3):
        text = "\n".join(part.strip() for part in parts if part.strip()).strip()
        length = len(text)
        if prompts.SYNOPSIS_MIN_CHARS <= length <= prompts.SYNOPSIS_MAX_CHARS:
            return text
        if length < prompts.SYNOPSIS_MIN_CHARS:
            gap = prompts.SYNOPSIS_MIN_CHARS - length + 180
            index = min(range(len(parts)), key=lambda i: len(parts[i]))
            floor = len(parts[index]) + gap
            logger.info("[synopsis] 还差 %s 字，补第 %s 段到 %s 字", gap, index + 1, floor)
            parts[index] = await _rewrite_chunk(
                parts[index] or sources[index], floor, floor + 220, True,
                facts=sources[index] if parts[index] else "",
            )
            continue
        fitted = _fit_length(text)
        logger.info("[synopsis] 超出 %s 字，裁到 %s 字", length - prompts.SYNOPSIS_MAX_CHARS, len(fitted))
        return fitted
    return _fit_length("\n".join(part.strip() for part in parts if part.strip()).strip())


async def _rewrite_keeping_length(source: str, harder: bool = False) -> str:
    """按段改成情节提要，总篇幅仍落在 8000 到 10000 字。"""
    chunks = _synopsis_chunks(source, 1600)
    total = sum(len(chunk) for chunk in chunks) or 1
    aim = 9000
    force = harder or _reads_like_novel(source)
    parts = []
    for chunk in chunks:
        quota = max(700, int(aim * len(chunk) / total))
        floor = max(560, int(quota * 0.92))
        ceiling = max(floor + 80, int(quota * 1.08))
        part = await _rewrite_chunk(chunk, floor, ceiling, force)
        logger.info(
            "[synopsis] 分段 %s 字改成 %s 字，正文痕迹 %s，目标 %s",
            len(chunk), len(part), _prose_hits(part), floor,
        )
        parts.append(part or chunk)
    return await _balance_to_range(parts, chunks)


def _backup_ready(project: Project, cache_key: str) -> bool:
    return (
        (project.synopsis_cache_key or "") == cache_key
        and _length_ok(project.synopsis_cache or "")
        and _verbosity_of(project.synopsis_cache_score or "") <= VERBOSITY_MAX
    )


def _take_synopsis_cache(project: Project, cache_key: str) -> bool:
    """缓存和当前思路、书名、癫文宝经一致时，换成正在看的这篇。"""
    cached = (project.synopsis_cache or "").strip()
    cached_score = _verbosity_of(project.synopsis_cache_score or "")
    cache_ok = (
        project.synopsis_cache_key == cache_key
        and _length_ok(cached)
        and cached_score <= VERBOSITY_MAX
    )
    if not cache_ok:
        if project.synopsis_cache or project.synopsis_cache_key:
            project.synopsis_cache = ""
            project.synopsis_cache_score = ""
            project.synopsis_cache_key = ""
        return False
    project.full_synopsis = cached
    project.synopsis_score = project.synopsis_cache_score or ""
    project.synopsis_cache = ""
    project.synopsis_cache_score = ""
    project.synopsis_cache_key = ""
    return True


_synopsis_warming: set[tuple[int, str]] = set()


async def _warm_synopsis_cache(project_id: int, idea: str, title: str, cache_key: str) -> None:
    """再写一篇概述放进备份，不改当前正在看的那篇。"""
    token = (project_id, cache_key)
    if token in _synopsis_warming:
        return
    _synopsis_warming.add(token)
    try:
        with Session(engine) as session:
            project = session.get(Project, project_id)
            if not project:
                return
            dianwen = prompts.resolve_dianwen(None, get_dianwen(session))
            if _synopsis_cache_key(idea, project.title, dianwen) != cache_key:
                return
            if _backup_ready(project, cache_key):
                return
            try:
                text, score = await _produce_scored_synopsis(idea, title or project.title, dianwen)
            except client.LLMError as e:
                logger.error("[synopsis] 预备下一篇失败：%s", e)
                return
            if len(text) < 1000 or not _accepted(text, score):
                logger.error(
                    "[synopsis] 预备的概述未达标：%s 字，啰嗦分 %s",
                    len(text), _verbosity_of(score),
                )
                return
            project = session.get(Project, project_id)
            if not project:
                return
            dianwen = prompts.resolve_dianwen(None, get_dianwen(session))
            if _synopsis_cache_key(idea, project.title, dianwen) != cache_key:
                return
            if _backup_ready(project, cache_key):
                return
            project.synopsis_cache = text
            project.synopsis_cache_score = score
            project.synopsis_cache_key = cache_key
            session.add(project)
            session.commit()
            logger.info("[synopsis] 已备好下一篇 project=%s len=%s", project_id, len(text))
    finally:
        _synopsis_warming.discard(token)


@router.post("/projects/{project_id}/synopsis/generate")
async def generate_full_synopsis(project_id: int, body: SynopsisGenerateRequest,
                                 background: BackgroundTasks,
                                 session: Session = Depends(get_session)):
    """用开头思路和癫文宝经写 8000 到 10000 字的全文概述，并打分。有备份就直接换上。"""
    idea = (body.idea or "").strip()
    if not idea:
        raise HTTPException(400, "请先写下开头或思路")
    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    dianwen = prompts.resolve_dianwen(None, get_dianwen(session))
    cache_key = _synopsis_cache_key(idea, project.title, dianwen)
    from_backup = _take_synopsis_cache(project, cache_key)
    if not from_backup:
        try:
            text, score = await _produce_scored_synopsis(idea, project.title, dianwen)
        except client.LLMError as e:
            raise HTTPException(502, str(e)) from e
        if not _accepted(text, score):
            verbosity = _verbosity_of(score)
            logger.error("全文概述未达标：%s 字，啰嗦分 %s", len(text), verbosity)
            raise HTTPException(
                502,
                f"这次是 {len(text)} 字，啰嗦分 {verbosity}。需要同时达到 8000 到 10000 字，并且啰嗦分不超过 2。",
            )
        project.full_synopsis = text
        project.synopsis_score = score
    project.opening_idea = idea
    project.updated_at = datetime.utcnow()
    session.add(project)
    session.commit()
    session.refresh(project)
    background.add_task(_warm_synopsis_cache, project.id, idea, project.title, cache_key)
    return {
        "project": project,
        "length": len(project.full_synopsis or ""),
        "from_backup": from_backup,
    }


@router.post("/projects/{project_id}/bible/from-synopsis")
async def bible_from_synopsis(project_id: int, body: BibleFromSynopsisRequest,
                              session: Session = Depends(get_session)):
    """用作者改过的全文概述填写故事圣经和角色。不改写这篇概述。"""
    synopsis = (body.synopsis or "").strip()
    if not synopsis:
        raise HTTPException(400, "请先写好全文概述")
    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    existing = session.exec(select(Character).where(Character.project_id == project_id)).all()
    has_bible = any((getattr(project, key) or "").strip() for key in ("premise", "mood", "style", "world_rules"))
    if (has_bible or existing) and not body.replace:
        raise HTTPException(
            409, "已有故事圣经或角色档案。确认后将按这篇概述覆盖，并删除现有角色的形象设定。全文概述保持不变。"
        )
    dianwen = prompts.resolve_dianwen(None, get_dianwen(session))
    count = body.core_character_count if body.core_character_count and body.core_character_count > 0 else 17
    messages = prompts.build_bible_from_synopsis_prompt(synopsis, project.title, dianwen, count)
    budget = client.output_token_budget(sum(len(m.get("content") or "") for m in messages))
    try:
        raw = await client.chat(messages, temperature=0.4, max_tokens=min(budget, 32768))
    except client.LLMError as e:
        raise HTTPException(502, str(e)) from e
    parsed = _extract_json(raw)
    if not isinstance(parsed, dict):
        logger.error("按概述填充故事圣经无法解析：%s", raw[:1000])
        raise HTTPException(502, "模型未返回可用的故事圣经，请再试一次")
    premise = _as_text(parsed.get("premise"))
    if not premise:
        raise HTTPException(502, "模型未写好故事背景，请再试一次")
    new_characters = _characters_from_json(project_id, parsed.get("characters"))
    if not new_characters:
        raise HTTPException(502, "模型未返回有效角色")
    project.full_synopsis = synopsis
    project.premise = premise
    project.mood = _as_text(parsed.get("mood"))
    project.style = _as_text(parsed.get("style"))
    project.world_rules = _as_text(parsed.get("world_rules"))
    new_title = _as_text(parsed.get("title"))
    if new_title and project.title.strip() in ("", "未命名作品"):
        project.title = new_title
    project.updated_at = datetime.utcnow()
    _delete_characters(session, existing)
    session.add(project)
    for ch in new_characters:
        session.add(ch)
    session.commit()
    session.refresh(project)
    for ch in new_characters:
        session.refresh(ch)
    return {"project": project, "characters": new_characters}


@router.delete("/projects/{project_id}")
def delete_project(project_id: int, session: Session = Depends(get_session)):
    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    # 级联删除关联数据
    for model in (Chapter, OutlineNode, Character, PlotThread, PlotDecision):
        for row in session.exec(
            select(model).where(model.project_id == project_id)
        ).all():
            session.delete(row)
    session.delete(project)
    session.commit()
    return {"ok": True}


# ---------------- Characters ----------------
@router.get("/projects/{project_id}/characters")
def list_characters(project_id: int, session: Session = Depends(get_session)):
    return session.exec(
        select(Character).where(Character.project_id == project_id)
    ).all()


@router.post("/projects/{project_id}/characters")
def create_character(project_id: int, body: CharacterCreate,
                     session: Session = Depends(get_session)):
    if not session.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    ch = Character(project_id=project_id, **body.model_dump())
    session.add(ch)
    session.commit()
    session.refresh(ch)
    return ch


@router.patch("/characters/{character_id}")
def update_character(character_id: int, body: CharacterUpdate,
                     session: Session = Depends(get_session)):
    ch = session.get(Character, character_id)
    if not ch:
        raise HTTPException(404, "角色不存在")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(ch, k, v)
    session.add(ch)
    session.commit()
    session.refresh(ch)
    return ch


@router.delete("/characters/{character_id}")
def delete_character(character_id: int, session: Session = Depends(get_session)):
    ch = session.get(Character, character_id)
    if not ch:
        raise HTTPException(404, "角色不存在")
    session.delete(ch)
    session.commit()
    return {"ok": True}


# ---------------- Plot threads（伏笔，只读 + 手动管理）----------------
@router.get("/projects/{project_id}/threads")
def list_threads(project_id: int, session: Session = Depends(get_session)):
    return session.exec(
        select(PlotThread).where(PlotThread.project_id == project_id)
    ).all()
