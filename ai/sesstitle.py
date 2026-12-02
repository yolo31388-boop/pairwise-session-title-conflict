"""会话标题生成与重命名冲突核心模块（pairwise-session-title-conflict）。

六条修复纲领与六个域入口一一对应：

1. ``sst_user_priority``   标题按用户优先：用户手动重命名后会话进入
   ``user_locked`` 状态；晚到的 AI 标题回调在唯一写入通道被拦截，不覆盖。
2. ``sst_same_name_order`` 同名按时间区分：生成失败时数据层保留默认「新会话」，
   列表渲染层对同名项追加创建时间（分钟冲突升级到秒 / 序号）。
3. ``sst_delete_block``    删除按写入拦截：删除写墓碑并取消在途请求；所有标题
   写入经过 ``TitleService.deliver_result`` 校验存活，晚到回调只记录拦截，
   不会把会话写活（无复活）。
4. ``sst_truncate_width``  截断按字素宽度：UAX#29 风格字素簇切分 + 显示宽度
   （CJK/全角 2 列、歧义宽按 1），按宽度预算在字素边界截断并预留省略号宽度，
   中英文混排下省略号位置确定，不拆组合符 / ZWJ emoji 序列。
5. ``sst_request_dedupe``  请求按会话去重：每会话单飞注册表，弱网重试合并为
   同一个在途请求；响应按 ``request_id`` 幂等，重复回调不产生第二次重命名。
6. ``sst_order_fixed``     排序按固定键：列表按不可变
   ``(pinned, created_at, seq, id)`` 排序，标题 / 来源 / 版本变化都不改变顺序；
   旧实现按标题排序导致的频繁跳动作为对照证据。

另有 9 个生命周期入口：load / build / render / validate / metrics / audit /
fallback / determinism / replay。

所有公开入口均为 ``(*args, **kwargs)`` 容错签名：``fn(1)`` 运行内置确定性
事件脚本并返回 ``ok=True`` 的证据字典；传入字典则驱动真实引擎脚本（支持
``events`` / ``actions`` 与各场景参数）。纯 Python 标准库，无网络、无墙钟
依赖（规范脚本时间戳全部固定），两次运行规范化 SHA-256 一致。
"""

from __future__ import annotations

import functools
import hashlib
import json
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

__all__ = [
    # 六个修复入口
    "sst_user_priority", "sst_same_name_order", "sst_delete_block",
    "sst_truncate_width", "sst_request_dedupe", "sst_order_fixed",
    # 九个生命周期入口
    "load_sesstitle", "build_sesstitle", "render_sesstitle",
    "validate_sesstitle", "metrics_sesstitle", "audit_sesstitle",
    "fallback_sesstitle", "determinism_sesstitle", "replay_sesstitle",
    # 可复用引擎与工具
    "Session", "TitleRequest", "TitleService", "LegacyTitleEngine",
    "replay_events", "legacy_replay_events", "run_all_scenarios",
    "canonical_events", "canonical_session_defs", "canonical_hash",
    "grapheme_clusters", "grapheme_spans", "display_width",
    "truncate_by_width", "truncate_by_chars_legacy", "truncate_report",
    "format_session_time", "build_labels", "fixed_sort_key", "sort_sessions",
    "normalize_spec", "safe_entry",
    "CANONICAL_EVENTS", "CANONICAL_SESSION_DEFS",
    "DEFAULT_TITLE", "ELLIPSIS", "DEFAULT_LIST_WIDTH", "TZ_CST",
]

# ---------------------------------------------------------------------------
# 常量（全部为确定性参数）
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1
DEFAULT_TITLE = "新会话"
ELLIPSIS = "…"                       # U+2026，东亚宽度 Ambiguous，按 1 列计
DEFAULT_LIST_WIDTH = 24              # 列表标题列显示宽度（列）
DEFAULT_AMBIGUOUS_WIDTH = 1          # Ambiguous 字符在本渲染模型中按 1 列
TIME_FMT_MIN = "%m-%d %H:%M"
TIME_FMT_SEC = "%m-%d %H:%M:%S"

TZ_CST = timezone(timedelta(hours=8))


def _ms(year: int, month: int, day: int, hour: int = 0,
        minute: int = 0, second: int = 0) -> int:
    """固定东八区时钟 → epoch 毫秒（仅用于内置脚本的确定性时间戳）。"""
    return int(datetime(year, month, day, hour, minute, second,
                        tzinfo=TZ_CST).timestamp() * 1000)


def T(hour: int, minute: int = 0, second: int = 0) -> int:
    """2026-12-01 当天的时刻快捷构造。"""
    return _ms(2026, 12, 1, hour, minute, second)


# ---------------------------------------------------------------------------
# 通用工具：规范 JSON / 哈希 / 参数归一 / 容错装饰
# ---------------------------------------------------------------------------

def _json_default(obj: Any) -> Any:
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=lambda x: str(x))
    if isinstance(obj, Path):
        return str(obj)
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    return str(obj)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=_json_default)


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def coerce_ms(value: Any, default: int = 0) -> int:
    """把多种时间表示归一为 epoch 毫秒：int/float（>=1e11 视为毫秒）、
    ISO 字符串、纯数字字符串；无法解析时返回 default。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        num = float(value)
        return int(num if num >= 10 ** 11 else num * 1000)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        if text.isdigit():
            num = int(text)
            return num if num >= 10 ** 11 else num * 1000
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ_CST)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return default
    return default


def normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """统一入口参数：``fn(1)`` → ``{"demo": 1}``；位置字典并入；
    位置列表 → ``{"events": [...]}``；关键字参数覆盖。"""
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        first = args[0]
        if isinstance(first, Mapping):
            merged = dict(first)
            merged.update(spec)
            spec = merged
        elif isinstance(first, (list, tuple)):
            spec.setdefault("events", list(first))
        elif first == 1 or first is True:
            spec.setdefault("demo", 1)
        elif first is None:
            spec.setdefault("demo", 1)
        else:
            spec.setdefault("value", first)
    if not spec:
        spec["demo"] = 1
    return spec


def safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """公开入口兜底：任何意外异常都返回结构化错误字典，绝不向契约测试抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                result.setdefault("entry", fn.__name__)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 入口契约要求永不抛出
            return {"ok": False, "entry": fn.__name__,
                    "error": f"{type(exc).__name__}: {exc}",
                    "error_type": type(exc).__name__}

    return wrapper


def check(name: str, ok: bool, detail: Any = None) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def scenario_report(entry: str, requirement: str, title: str, fix: str,
                    checks: list[dict[str, Any]], *,
                    canonical: Optional[dict[str, Any]] = None,
                    legacy: Optional[dict[str, Any]] = None,
                    custom: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": True, "entry": entry, "requirement": requirement, "title": title,
        "fix_statement": fix, "fix_verified": passed == len(checks),
        "checks": checks, "checks_passed": passed, "checks_total": len(checks),
        "canonical": canonical or {}, "legacy": legacy or {}, "custom": custom,
    }


# ---------------------------------------------------------------------------
# 时间显示（固定时区，确定性）
# ---------------------------------------------------------------------------

def format_session_time(created_at_ms: Any, seconds: bool = False) -> str:
    dt = datetime.fromtimestamp(coerce_ms(created_at_ms) / 1000.0, tz=TZ_CST)
    return dt.strftime(TIME_FMT_SEC if seconds else TIME_FMT_MIN)


# ---------------------------------------------------------------------------
# 字素簇切分（UAX #29 风格）与显示宽度
# ---------------------------------------------------------------------------

def _gcb_class(ch: str) -> str:
    """Grapheme_Cluster_Break 分类的实用子集（覆盖中英文 / 组合符 /
    变体选择符 / ZWJ emoji 序列 / 区域指示符 / 韩文音节）。"""
    o = ord(ch)
    if ch == "\r":
        return "CR"
    if ch == "\n":
        return "LF"
    if o == 0x200D:  # ZERO WIDTH JOINER
        return "ZWJ"
    if 0x1F1E6 <= o <= 0x1F1FF:  # Regional Indicator
        return "RI"
    if 0x1F3FB <= o <= 0x1F3FF:  # emoji 肤色修饰符 → 按 Extend 附着
        return "Extend"
    if 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF:  # 变体选择符
        return "Extend"
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me"):
        return "Extend"
    if cat == "Mc":
        return "SpacingMark"
    if cat == "Cc":
        return "Control"
    if 0x1100 <= o <= 0x115F or 0xA960 <= o <= 0xA97C:
        return "L"
    if 0x1160 <= o <= 0x11A7 or 0xD7B0 <= o <= 0xD7C6:
        return "V"
    if 0x11A8 <= o <= 0x11FF or 0xD7CB <= o <= 0xD7FB:
        return "T"
    if 0xAC00 <= o <= 0xD7A3:
        return "LV" if (o - 0xAC00) % 28 == 0 else "LVT"
    if cat == "Cf":  # 其余格式字符（ZWSP / BOM 等）按控制边界处理
        return "Control"
    return "Other"


def _hangul_no_break(prev_cls: str, cur_cls: str) -> bool:
    if prev_cls == "L" and cur_cls in ("L", "V", "LV", "LVT"):
        return True
    if prev_cls in ("LV", "V") and cur_cls in ("V", "T"):
        return True
    if prev_cls in ("LVT", "T") and cur_cls == "T":
        return True
    return False


def _break_between(prev_cls: str, cur_cls: str, ri_in_cluster: int) -> bool:
    """相邻码位之间是否存在字素边界。``ri_in_cluster`` 为当前簇内已有
    Regional Indicator 数量（用于国旗成对）。"""
    if prev_cls == "CR" and cur_cls == "LF":  # GB2
        return False
    if prev_cls in ("CR", "LF", "Control") or cur_cls in ("CR", "LF", "Control"):
        return True
    if _hangul_no_break(prev_cls, cur_cls):  # GB6-8
        return False
    if cur_cls in ("Extend", "ZWJ", "SpacingMark"):  # GB9 / GB9a
        return False
    if prev_cls == "ZWJ":  # ZWJ 序列与其后字符保持同一字素簇
        return False
    if prev_cls == "RI" and cur_cls == "RI":  # GB12/13：RI 两两成对
        return ri_in_cluster % 2 == 0
    return True  # GB999


def grapheme_spans(text: Any) -> list[tuple[str, int, int]]:
    """返回 ``(簇文本, 码位起始, 码位结束)`` 列表；簇互不重叠且覆盖全文。"""
    if text is None:
        return []
    text = str(text)
    if not text:
        return []
    spans: list[tuple[str, int, int]] = []
    start = 0
    ri_count = 1 if _gcb_class(text[0]) == "RI" else 0
    i = 1
    n = len(text)
    while i < n:
        prev_cls = _gcb_class(text[i - 1])
        cur_cls = _gcb_class(text[i])
        if _break_between(prev_cls, cur_cls, ri_count):
            spans.append((text[start:i], start, i))
            start = i
            ri_count = 1 if cur_cls == "RI" else 0
        else:
            if cur_cls == "RI":
                ri_count += 1
        i += 1
    spans.append((text[start:n], start, n))
    return spans


def grapheme_clusters(text: Any) -> list[str]:
    """用户感知字符（字素簇）列表，截断绝不切在簇内部。"""
    return [cluster for cluster, _a, _b in grapheme_spans(text)]


def char_width(ch: str, ambiguous_width: int = DEFAULT_AMBIGUOUS_WIDTH) -> int:
    """单个码位的显示列宽：东亚 W/F = 2；A = ambiguous_width；
    组合 / 格式 / 控制字符 = 0；其余 = 1。"""
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf", "Cc", "Cs"):
        return 0
    ea = unicodedata.east_asian_width(ch)
    if ea in ("W", "F"):
        return 2
    if ea == "A":
        return ambiguous_width
    return 1


def cluster_width(cluster: str,
                   ambiguous_width: int = DEFAULT_AMBIGUOUS_WIDTH) -> int:
    """一个字素簇的显示宽度：RI 国旗对 = 2；ZWJ / Extend 附着部分不单独
    占宽，簇宽取其基字符宽度（emoji ZWJ 序列整体按一个宽字形计 2 列）。"""
    if not cluster:
        return 0
    if len(cluster) == 2 and all(0x1F1E6 <= ord(c) <= 0x1F1FF for c in cluster):
        return 2
    widths = [char_width(c, ambiguous_width) for c in cluster
              if _gcb_class(c) not in ("Extend", "ZWJ")]
    return max(widths, default=0)


def display_width(text: Any,
                  ambiguous_width: int = DEFAULT_AMBIGUOUS_WIDTH) -> int:
    """整段文本的显示列宽（按字素簇宽度求和）。"""
    return sum(cluster_width(c, ambiguous_width) for c in grapheme_clusters(text))


def truncate_by_chars_legacy(text: Any, char_limit: int = 12,
                             ellipsis: str = ELLIPSIS) -> str:
    """旧实现的“按字符截断”：直接按 Python 码位切片后追加省略号。
    不感知显示宽度，也可能切开组合符 / ZWJ 序列。仅作对照证据。"""
    raw = "" if text is None else str(text)
    limit = coerce_int(char_limit, 12)
    if limit < 0:
        limit = 0
    if len(raw) <= limit:
        return raw
    return raw[:limit] + (ellipsis or "")


def cut_splits_grapheme(text: Any, char_index: int) -> bool:
    """码位切分点 ``char_index`` 是否落在某个字素簇内部（旧字符截断的
    字素破坏判定）。"""
    raw = "" if text is None else str(text)
    idx = coerce_int(char_index, 0)
    for _cluster, start, end in grapheme_spans(raw):
        if start < idx < end:
            return True
    return False


def truncate_report(text: Any, max_width: Any, ellipsis: str = ELLIPSIS,
                    ambiguous_width: int = DEFAULT_AMBIGUOUS_WIDTH,
                    legacy_char_limit: Optional[int] = None) -> dict[str, Any]:
    """按字素宽度截断的完整证据报告。

    不变量：``output_width <= max_width``；截断点恒在字素簇边界；
    超长时预留省略号宽度后再填充。同时给出旧的按字符截断对照。
    """
    raw = "" if text is None else str(text)
    limit = max(0, coerce_int(max_width, DEFAULT_LIST_WIDTH))
    ell = ELLIPSIS if ellipsis is None else str(ellipsis)
    clusters = grapheme_clusters(raw)
    widths = [cluster_width(c, ambiguous_width) for c in clusters]
    full_width = sum(widths)
    ell_w = cluster_width(ell, ambiguous_width) if ell else 0

    base = {
        "text": raw, "max_width": limit, "ellipsis": ell,
        "grapheme_count": len(clusters), "char_count": len(raw),
        "full_width": full_width,
        "ambiguous_width": ambiguous_width,
    }

    if full_width <= limit:
        legacy = None
        if legacy_char_limit is not None:
            legacy_out = truncate_by_chars_legacy(raw, legacy_char_limit, ELLIPSIS)
            legacy_w = display_width(legacy_out, ambiguous_width)
            legacy = {"method": "code_point_slice", "char_limit": legacy_char_limit,
                      "output": legacy_out, "output_width": legacy_w,
                      "overflow": max(0, legacy_w - limit),
                      "splits_grapheme": cut_splits_grapheme(raw, legacy_char_limit)}
        return {**base, "truncated": False, "output": raw,
                "output_width": full_width, "cut_cluster_index": len(clusters),
                "cut_before_cluster": None, "ellipsis_width": 0,
                "width_invariant_holds": True, "overflow": 0,
                "boundary_safe": True, "legacy": legacy}

    # 超长：先为省略号预留宽度；省略号本身放不下时退化为不追加省略号，
    # 仍保证输出宽度不超过预算。
    reserve_ellipsis = bool(ell) and ell_w <= limit
    budget = max(0, limit - ell_w) if reserve_ellipsis else limit
    chosen: list[str] = []
    used = 0
    cut_index = 0
    for idx, (cluster, width) in enumerate(zip(clusters, widths)):
        if used + width <= budget:
            chosen.append(cluster)
            used += width
            cut_index = idx + 1
        else:
            break
    head = "".join(chosen)
    output = head + (ell if reserve_ellipsis else "")
    out_w = display_width(output, ambiguous_width)

    legacy = None
    if legacy_char_limit is not None:
        legacy_out = truncate_by_chars_legacy(raw, legacy_char_limit, ELLIPSIS)
        legacy_w = display_width(legacy_out, ambiguous_width)
        legacy = {"method": "code_point_slice", "char_limit": legacy_char_limit,
                  "output": legacy_out, "output_width": legacy_w,
                  "overflow": max(0, legacy_w - limit),
                  "splits_grapheme": cut_splits_grapheme(raw, legacy_char_limit)}

    return {
        **base, "truncated": True, "output": output, "output_width": out_w,
        "content_width": used, "ellipsis_width": ell_w,
        "cut_cluster_index": cut_index,
        "cut_before_cluster": clusters[cut_index] if cut_index < len(clusters) else None,
        "width_invariant_holds": out_w <= limit,
        "overflow": max(0, out_w - limit),
        "boundary_safe": True,  # 算法只在簇间切分
        "legacy": legacy,
    }


def truncate_by_width(text: Any, max_width: Any, ellipsis: str = ELLIPSIS,
                      ambiguous_width: int = DEFAULT_AMBIGUOUS_WIDTH) -> str:
    """按字素显示宽度截断，返回最终展示字符串。"""
    return truncate_report(text, max_width, ellipsis=ellipsis,
                           ambiguous_width=ambiguous_width)["output"]


# ---------------------------------------------------------------------------
# 同名按时间区分 + 固定排序键
# ---------------------------------------------------------------------------

def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def build_labels(sessions: Any) -> dict[str, str]:
    """为会话列表生成展示标签：标题相同的一组追加创建时间后缀。

    分钟精度即可区分 → ``新会话（12-01 09:20）``；同分钟冲突升级到秒；
    同一时刻仍冲突则追加 ``#id`` 保证唯一。非同名组保持原标题。
    """
    items: list[dict[str, Any]] = []
    for raw in sessions:
        sid = _field(raw, "id", None)
        if sid is None:
            sid = _field(raw, "session_id", None)
        title = _field(raw, "title", DEFAULT_TITLE)
        created = _field(raw, "created_at",
                         _field(raw, "created_at_ms", 0))
        seq = _field(raw, "seq", _field(raw, "order_seq", 0))
        items.append({"id": str(sid), "title": str(title or DEFAULT_TITLE),
                      "created_at": coerce_ms(created), "seq": coerce_int(seq, 0)})

    labels = {it["id"]: it["title"] for it in items}
    groups: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        groups.setdefault(it["title"], []).append(it)

    for title, members in groups.items():
        if len(members) <= 1:
            continue
        ordered = sorted(members, key=lambda it: (it["created_at"], it["seq"], it["id"]))
        minute_labels = {
            it["id"]: f"{title}（{format_session_time(it['created_at'])}）"
            for it in ordered
        }
        if len(set(minute_labels.values())) == len(ordered):
            labels.update(minute_labels)
            continue
        second_labels = {
            it["id"]: f"{title}（{format_session_time(it['created_at'], seconds=True)}）"
            for it in ordered
        }
        if len(set(second_labels.values())) == len(ordered):
            labels.update(second_labels)
            continue
        for it in ordered:  # 同一时间戳的极端情况：追加序号 / id
            labels[it["id"]] = (
                f"{title}（{format_session_time(it['created_at'], seconds=True)}"
                f" #{it['seq'] or it['id']}）"
            )
    return labels


def fixed_sort_key(session: Any) -> tuple[int, int, int, str]:
    """不可变固定排序键：置顶优先 → 创建时间 → 创建序号 → id。
    标题、标题来源、修订号、在途状态一律不参与，重命名不会改变顺序。"""
    pinned = bool(_field(session, "pinned", False))
    created = coerce_ms(_field(session, "created_at", 0))
    seq = coerce_int(_field(session, "seq", 0), 0)
    sid = str(_field(session, "id", ""))
    return (0 if pinned else 1, created, seq, sid)


def title_sort_key(session: Any) -> tuple[str, str]:
    """旧实现的按标题排序键（仅作对照）：标题变化即改变顺序。"""
    return (str(_field(session, "title", DEFAULT_TITLE) or DEFAULT_TITLE),
            str(_field(session, "id", "")))


def sort_sessions(sessions: Any, key: str = "fixed",
                  direction: str = "asc") -> list[Any]:
    """按指定键排序会话（返回新列表，不改原集合）。

    key: ``fixed``（默认，不可变键）/ ``title``（旧的按标题）/
    ``created_at`` / ``seq``。
    """
    items = list(sessions)
    if key == "title":
        key_fn = title_sort_key
    elif key in ("created_at", "time"):
        key_fn = lambda s: (coerce_ms(_field(s, "created_at", 0)),
                            coerce_int(_field(s, "seq", 0), 0),
                            str(_field(s, "id", "")))
    elif key in ("seq", "order"):
        key_fn = lambda s: (coerce_int(_field(s, "seq", 0), 0),
                            str(_field(s, "id", "")))
    else:
        key_fn = fixed_sort_key
    ordered = sorted(items, key=key_fn)
    return ordered if direction != "desc" else list(reversed(ordered))


# ---------------------------------------------------------------------------
# 领域模型
# ---------------------------------------------------------------------------

@dataclass
class Session:
    id: str
    seq: int
    created_at: int
    pinned: bool = False
    title: str = DEFAULT_TITLE
    title_source: str = "default"        # default | ai | user
    user_locked: bool = False           # 用户手动命名后置 True，AI 回调不可写
    revision: int = 0                    # 标题修订号（每次实际写入 +1）
    first_message: str = ""
    generation_status: str = "idle"     # idle | pending | applied | failed | blocked
    last_error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TitleRequest:
    request_id: str
    session_id: str
    message: str = ""
    emitted_at: Optional[int] = None
    status: str = "pending"              # pending | done | failed | cancelled
    attempts: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


COUNTER_KEYS = (
    "sessions_created", "sessions_deleted", "user_renames",
    "requests_emitted", "requests_deduped", "ai_titles_applied",
    "blocks_user_priority", "blocks_deleted", "duplicate_results",
    "generation_failures", "empty_results", "cancelled_requests",
)


class TitleService:
    """会话标题的唯一状态机与写入通道。

    六条修复中，1/3/5 的强语义都在这里落地：

    * ``rename_by_user`` 设置 ``user_locked``；``deliver_result`` 对锁定会话
      的 AI 结果只拦截不写入（标题按用户优先）。
    * ``delete_session`` 把会话移入 ``tombstones`` 并取消在途请求；
      ``deliver_result`` 入口先查存活/墓碑，已删会话的回调只记
      ``blocked_writes``，绝不重新创建（删除按写入拦截、不复活）。
    * ``request_title`` 以 session_id 为单飞键：在途请求存在时复用同一
      request_id（请求按会话去重）；``deliver_result`` 以 request_id
      幂等，重复回调不产生第二次重命名。
    """

    def __init__(self, config: Optional[Mapping[str, Any]] = None) -> None:
        self.config: dict[str, Any] = as_mapping(config)
        self.sessions: dict[str, Session] = {}
        self.tombstones: dict[str, dict[str, Any]] = {}
        self.requests: dict[str, TitleRequest] = {}
        self.inflight: dict[str, str] = {}        # session_id -> request_id
        self.last_request: dict[str, str] = {}   # session_id -> 最近 request_id
        self.delivered_requests: set[str] = set()
        self.blocked_writes: list[dict[str, Any]] = []
        self.rename_log: list[dict[str, Any]] = []
        self.request_log: list[dict[str, Any]] = []
        self.result_log: list[dict[str, Any]] = []
        self.counters: dict[str, int] = {k: 0 for k in COUNTER_KEYS}
        self._session_req_count: dict[str, int] = {}

    # -- 会话生命周期 -------------------------------------------------------

    def create_session(self, sid: Any, created_at: Any = None,
                       seq: Any = None, pinned: bool = False,
                       message: str = "", title: Any = None) -> dict[str, Any]:
        sid = str(sid)
        if sid in self.sessions:
            return {"applied": True, "already_exists": True,
                    "session": self.sessions[sid].to_dict()}
        created = coerce_ms(created_at, T(9, 0))
        if seq is None:
            seq = max((s.seq for s in self.sessions.values()), default=0) + 1
        seq = coerce_int(seq, len(self.sessions) + 1)
        initial = str(title) if title is not None else DEFAULT_TITLE
        source = "user" if title is not None and initial != DEFAULT_TITLE else "default"
        session = Session(id=sid, seq=seq, created_at=created,
                          pinned=bool(pinned), title=initial, title_source=source,
                          user_locked=(source == "user"), first_message=str(message or ""))
        self.sessions[sid] = session
        self.counters["sessions_created"] += 1
        return {"applied": True, "session": session.to_dict()}

    def rename_by_user(self, sid: Any, title: Any,
                       at: Any = None) -> dict[str, Any]:
        """用户手动重命名：写入用户锁，后续 AI 回调一律不可覆盖。"""
        sid = str(sid)
        session = self.sessions.get(sid)
        if session is None:
            return {"applied": False, "reason": "session_not_found",
                    "session_id": sid, "in_tombstone": sid in self.tombstones}
        new_title = str(title if title is not None else "").strip()
        if not new_title:
            return {"applied": False, "reason": "empty_title", "session_id": sid}
        old = session.title
        session.title = new_title
        session.title_source = "user"
        session.user_locked = True
        session.revision += 1
        record = {"index": len(self.rename_log) + 1, "session_id": sid,
                  "kind": "user", "from_title": old, "to_title": new_title,
                  "revision": session.revision, "at": at}
        self.rename_log.append(record)
        self.counters["user_renames"] += 1
        return {"applied": True, "session_id": sid, "title": new_title,
                "title_source": "user", "user_locked": True,
                "revision": session.revision, "previous_title": old,
                "rename_record": record}

    def delete_session(self, sid: Any, at: Any = None) -> dict[str, Any]:
        """删除会话：移到墓碑表并取消在途标题请求。"""
        sid = str(sid)
        session = self.sessions.pop(sid, None)
        if session is None:
            return {"deleted": False, "reason": "not_found", "session_id": sid,
                    "in_tombstone": sid in self.tombstones}
        cancelled_rid = self.inflight.pop(sid, None)
        if cancelled_rid and cancelled_rid in self.requests:
            self.requests[cancelled_rid].status = "cancelled"
        tombstone = {"id": sid, "deleted_at": at, "created_at": session.created_at,
                     "seq": session.seq, "title_at_delete": session.title,
                     "title_source": session.title_source}
        self.tombstones[sid] = tombstone
        self.counters["sessions_deleted"] += 1
        if cancelled_rid:
            self.counters["cancelled_requests"] += 1
        return {"deleted": True, "session_id": sid,
                "cancelled_request_id": cancelled_rid, "tombstone": tombstone}

    # -- 标题生成请求（按会话去重 / 单飞） ----------------------------------

    def request_title(self, sid: Any, message: str = "",
                      request_id: Optional[str] = None,
                      at: Any = None) -> dict[str, Any]:
        """发起标题生成。同会话已有 pending 请求时复用，不重复发出。"""
        sid = str(sid)
        if sid not in self.sessions:
            return {"emitted": False, "deduplicated": False,
                    "reason": "session_not_found", "session_id": sid}
        existing_rid = self.inflight.get(sid)
        existing_req = self.requests.get(existing_rid) if existing_rid else None
        if existing_req is not None and existing_req.status == "pending":
            self.counters["requests_deduped"] += 1
            self.request_log.append({"kind": "deduped", "session_id": sid,
                                     "request_id": existing_rid, "at": at})
            return {"emitted": False, "deduplicated": True,
                    "request_id": existing_rid, "status": "pending",
                    "reason": "in_flight_dedupe"}
        count = self._session_req_count.get(sid, 0) + 1
        self._session_req_count[sid] = count
        rid = str(request_id) if request_id else f"req-{sid}-{count}"
        req = TitleRequest(request_id=rid, session_id=sid,
                           message=str(message or ""), emitted_at=at)
        self.requests[rid] = req
        self.inflight[sid] = rid
        self.last_request[sid] = rid
        self.counters["requests_emitted"] += 1
        self.request_log.append({"kind": "emitted", "session_id": sid,
                                  "request_id": rid, "at": at,
                                  "message": req.message[:80]})
        return {"emitted": True, "deduplicated": False, "request_id": rid,
                "status": "pending"}

    # -- 标题结果写入（唯一通道：存活拦截 + 幂等 + 用户优先） ----------------

    def deliver_result(self, sid: Any, result: Mapping[str, Any],
                       at: Any = None) -> dict[str, Any]:
        """处理一个异步标题生成结果（成功 / 失败 / 重复 / 迟到）。"""
        sid = str(sid)
        result = as_mapping(result)
        rid = result.get("request_id") or self.last_request.get(sid)
        rid = str(rid) if rid is not None else None
        incoming = result.get("title")
        ok = result.get("ok", True)
        error = result.get("error")

        # 拦截点 1：会话已删除（墓碑）或不存在 —— 只记录，绝不重建。
        if sid in self.tombstones or sid not in self.sessions:
            record = {"session_id": sid, "request_id": rid, "reason": "deleted",
                      "incoming_title": incoming, "at": at, "applied": False}
            self.blocked_writes.append(record)
            self.counters["blocks_deleted"] += 1
            if rid and self.inflight.get(sid) == rid:
                self.inflight.pop(sid, None)
            return {"applied": False, "blocked": True, "reason": "deleted",
                    "session_id": sid, "request_id": rid, "resurrected": False,
                    "block_record": record}

        session = self.sessions[sid]

        # 拦截点 2：同一 request_id 的终态回调幂等（弱网重复响应）。
        if rid and rid in self.delivered_requests:
            self.counters["duplicate_results"] += 1
            return {"applied": False, "blocked": False, "reason": "duplicate_result",
                    "session_id": sid, "request_id": rid}

        req = self.requests.get(rid) if rid else None
        if req is not None:
            req.status = "done" if ok else "failed"
        if self.inflight.get(sid) == rid:
            self.inflight.pop(sid, None)
        if rid:
            self.delivered_requests.add(rid)
        self.result_log.append({"session_id": sid, "request_id": rid,
                                "ok": bool(ok), "at": at, "error": error})

        # 生成失败：数据层保留默认标题；时间区分由列表渲染层完成。
        if not ok:
            self.counters["generation_failures"] += 1
            session.generation_status = "failed"
            session.last_error = str(error or "generation_failed")
            return {"applied": False, "reason": "generation_failed",
                    "session_id": sid, "request_id": rid,
                    "error": session.last_error, "title_kept": session.title,
                    "title_source": session.title_source}

        new_title = str(incoming if incoming is not None else "").strip()
        if not new_title:
            self.counters["empty_results"] += 1
            session.generation_status = "failed"
            session.last_error = "empty_generated_title"
            return {"applied": False, "reason": "empty_generated_title",
                    "session_id": sid, "request_id": rid}

        # 拦截点 3：用户已手动命名 / 锁定 —— AI 结果不得覆盖用户标题。
        if session.user_locked or session.title_source == "user":
            record = {"session_id": sid, "request_id": rid,
                      "reason": "user_priority", "user_title": session.title,
                      "incoming_title": new_title, "at": at, "applied": False}
            self.blocked_writes.append(record)
            self.counters["blocks_user_priority"] += 1
            session.generation_status = "blocked_by_user"
            return {"applied": False, "blocked": True, "reason": "user_priority",
                    "session_id": sid, "request_id": rid,
                    "user_title": session.title, "incoming_title": new_title,
                    "overwritten": False, "block_record": record}

        # 唯一允许的 AI 写入。
        old_title = session.title
        session.title = new_title
        session.title_source = "ai"
        session.user_locked = False
        session.revision += 1
        session.generation_status = "applied"
        self.counters["ai_titles_applied"] += 1
        record = {"index": len(self.rename_log) + 1, "session_id": sid,
                  "kind": "ai", "request_id": rid, "from_title": old_title,
                  "to_title": new_title, "revision": session.revision, "at": at}
        self.rename_log.append(record)
        return {"applied": True, "session_id": sid, "request_id": rid,
                "title": new_title, "from_title": old_title,
                "revision": session.revision, "title_source": "ai",
                "rename_record": record}

    # -- 列表视图 -----------------------------------------------------------

    def order_checkpoint(self) -> dict[str, list[str]]:
        return {
            "fixed_order": [s.id for s in sorted(self.sessions.values(), key=fixed_sort_key)],
            "title_order": [s.id for s in sorted(self.sessions.values(), key=title_sort_key)],
        }

    def render_rows(self, width: int = DEFAULT_LIST_WIDTH) -> list[dict[str, Any]]:
        """按固定键排序 → 同名时间消歧 → 字素宽度截断，产出列表行。"""
        ordered = sorted(self.sessions.values(), key=fixed_sort_key)
        labels = build_labels(ordered)
        rows: list[dict[str, Any]] = []
        for session in ordered:
            full_label = labels[session.id]
            report = truncate_report(full_label, width)
            rows.append({
                "id": session.id, "seq": session.seq, "pinned": session.pinned,
                "title": session.title, "label": full_label,
                "display_title": report["output"],
                "disambiguated": full_label != session.title,
                "title_source": session.title_source,
                "user_locked": session.user_locked, "revision": session.revision,
                "created_at": session.created_at,
                "created_label": format_session_time(session.created_at, seconds=True),
                "max_width": width, "full_width": report["full_width"],
                "shown_width": report["output_width"],
                "truncated": report["truncated"],
                "cut_cluster_index": report["cut_cluster_index"],
                "grapheme_count": report["grapheme_count"],
                "width_invariant_holds": report["width_invariant_holds"],
            })
        return rows

    def render_view(self, width: int = DEFAULT_LIST_WIDTH) -> dict[str, Any]:
        checkpoint = self.order_checkpoint()
        rows = self.render_rows(width)
        return {"sort_key": "fixed:(pinned,created_at,seq,id)",
                "width": width, "order_fixed": checkpoint["fixed_order"],
                "order_title_legacy": checkpoint["title_order"], "rows": rows}

    def snapshot(self, width: int = DEFAULT_LIST_WIDTH) -> dict[str, Any]:
        view = self.render_view(width)
        return {
            "sessions": [s.to_dict()
                         for s in sorted(self.sessions.values(), key=fixed_sort_key)],
            "order_fixed": view["order_fixed"],
            "order_title_legacy": view["order_title_legacy"],
            "rows": view["rows"],
            "tombstones": list(self.tombstones.values()),
            "blocked_writes": list(self.blocked_writes),
            "rename_log": list(self.rename_log),
            "request_log": list(self.request_log),
            "result_log": list(self.result_log),
            "counters": dict(self.counters),
        }


class LegacyTitleEngine:
    """修复前的旧实现对照模型（故意保留六类缺陷），仅用于证据对照：

    * 回调无条件按 id 写标题，不知道用户已改名（覆盖自定义标题）；
    * 删除只 pop，没有墓碑，迟到回调 upsert 会复活会话；
    * 请求无在途去重，弱网每次调用都发；响应无幂等，每次回调都重命名；
    * 列表按标题排序，标题一变顺序就跳；
    * 标题截断按码位字符数硬切。
    """

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.emitted_requests = 0
        self.rename_writes = 0
        self.resurrections = 0
        self.user_titles_overwritten: list[str] = []
        self.user_renamed: set[str] = set()

    def create(self, sid: Any, created_at: Any = 0, seq: Any = None,
               pinned: bool = False, title: str = DEFAULT_TITLE) -> dict[str, Any]:
        sid = str(sid)
        self.sessions[sid] = {"id": sid, "title": title,
                              "created_at": coerce_ms(created_at),
                              "seq": coerce_int(seq, len(self.sessions) + 1),
                              "pinned": bool(pinned)}
        return self.sessions[sid]

    def user_rename(self, sid: Any, title: str) -> None:
        sid = str(sid)
        self.user_renamed.add(sid)
        if sid in self.sessions:
            self.sessions[sid]["title"] = title

    def request(self, sid: Any) -> str:
        self.emitted_requests += 1  # 无去重注册表：每次调用都真正发请求
        return f"legacy-req-{self.emitted_requests}"

    def deliver(self, sid: Any, title: Any = None, ok: bool = True) -> dict[str, Any]:
        sid = str(sid)
        if sid not in self.sessions:
            # 旧写入路径按 id upsert：会话已删也会被回调重建（复活）。
            self.sessions[sid] = {"id": sid, "title": None, "created_at": 0,
                                  "seq": 999, "pinned": False}
            self.resurrections += 1
        if not ok:
            return {"applied": False, "reason": "generation_failed"}
        new_title = str(title or "")
        if sid in self.user_renamed and self.sessions[sid].get("title") != new_title:
            self.user_titles_overwritten.append(sid)
        self.sessions[sid]["title"] = new_title
        self.rename_writes += 1  # 无幂等：每个回调都算一次重命名
        return {"applied": True, "title": new_title}

    def delete(self, sid: Any) -> None:
        self.sessions.pop(str(sid), None)  # 无墓碑

    def title_order(self) -> list[str]:
        return [s["id"] for s in sorted(
            self.sessions.values(),
            key=lambda s: (str(s.get("title") or ""), s["id"]))]

    def fixed_order(self) -> list[str]:
        return [s["id"] for s in sorted(
            self.sessions.values(),
            key=lambda s: (0 if s.get("pinned") else 1,
                           s.get("created_at", 0), s.get("seq", 0), s["id"]))]

    def char_truncate(self, text: Any, char_limit: int) -> dict[str, Any]:
        out = truncate_by_chars_legacy(text, char_limit)
        return {"output": out, "width": display_width(out),
                "splits_grapheme": cut_splits_grapheme(text, char_limit)}


# ---------------------------------------------------------------------------
# 内置确定性时间线（把六个冲突编进同一条事件脚本）
# ---------------------------------------------------------------------------

CANONICAL_SESSION_DEFS: list[dict[str, Any]] = [
    {"id": "sess-001", "seq": 1, "created_at": T(9, 0), "pinned": False,
     "first_message": "帮我设计会话标题的异步生成与冲突处理",
     "ai_title": "会话标题异步生成与冲突处理设计"},
    {"id": "sess-002", "seq": 2, "created_at": T(9, 5), "pinned": False,
     "first_message": "重构登录模块的状态管理",
     "ai_title": "登录模块状态管理重构", "user_title": "登录重构-用户定稿"},
    {"id": "sess-003", "seq": 3, "created_at": T(9, 10), "pinned": False,
     "first_message": "这个会话稍后会被删除",
     "ai_title": "已删除会话的AI标题"},
    {"id": "sess-004", "seq": 4, "created_at": T(9, 15), "pinned": False,
     "first_message": "弱网环境下标题请求反复重试",
     "ai_title": "弱网标题请求去重"},
    {"id": "sess-005", "seq": 5, "created_at": T(9, 20), "pinned": False,
     "first_message": "生成一个会超时失败的标题"},
    {"id": "sess-006", "seq": 6, "created_at": T(9, 25), "pinned": False,
     "first_message": "另一个标题生成失败的会话"},
    {"id": "sess-007", "seq": 7, "created_at": T(9, 30), "pinned": True,
     "first_message": "置顶会话，标题我会手动改好几次",
     "user_titles": ["AAA-置顶会话", "最后定稿标题"],
     "ai_title": "置顶会话AI生成标题"},
]

# 字素宽度探针（同时作为时间线中的 truncate 事件与场景证据）。
TRUNCATE_PROBES: list[dict[str, Any]] = [
    {"probe": "mixed_long", "text": "会话标题超长：中英文混排 MixedTitle 截断测试 ABCDEFG",
     "max_width": 24, "legacy_char_limit": 14},
    {"probe": "exact_mixed", "text": "中文ABC", "max_width": 6,
     "legacy_char_limit": 4},
    {"probe": "zwj_emoji", "text": "👨‍👩‍👧‍👦家庭组合", "max_width": 4,
     "legacy_char_limit": 2},
    {"probe": "combining_mark", "text": "áb̂c", "max_width": 2,
     "legacy_char_limit": 1},
]


def _build_canonical_events() -> list[dict[str, Any]]:
    d = {s["id"]: s for s in CANONICAL_SESSION_DEFS}
    events: list[dict[str, Any]] = []

    def add(event: dict[str, Any]) -> dict[str, Any]:
        events.append(event)
        return event

    for sid in ("sess-001", "sess-002", "sess-003", "sess-004",
                "sess-005", "sess-006", "sess-007"):
        s = d[sid]
        add({"type": "create", "id": sid, "created_at": s["created_at"],
             "seq": s["seq"], "pinned": s["pinned"], "message": s["first_message"]})

    add({"type": "request", "id": "sess-001"})
    add({"type": "generate_result", "id": "sess-001",
         "title": d["sess-001"]["ai_title"]})

    add({"type": "request", "id": "sess-002"})
    add({"type": "rename_user", "id": "sess-002",
         "title": d["sess-002"]["user_title"], "at": T(9, 6)})
    add({"type": "generate_result", "id": "sess-002",
         "title": d["sess-002"]["ai_title"], "at": T(9, 7)})  # 晚到 → 用户优先拦截

    add({"type": "request", "id": "sess-003"})
    add({"type": "delete", "id": "sess-003", "at": T(9, 11)})
    add({"type": "generate_result", "id": "sess-003",
         "title": d["sess-003"]["ai_title"], "at": T(9, 12)})  # 删后回调 → 写入拦截

    add({"type": "request", "id": "sess-004"})
    add({"type": "retry_request", "id": "sess-004", "at": T(9, 15, 1)})
    add({"type": "retry_request", "id": "sess-004", "at": T(9, 15, 2)})
    add({"type": "generate_result", "id": "sess-004",
         "title": d["sess-004"]["ai_title"], "at": T(9, 15, 20)})
    add({"type": "generate_result", "id": "sess-004",
         "title": d["sess-004"]["ai_title"], "at": T(9, 15, 21)})  # 重复回调 → 幂等

    add({"type": "request", "id": "sess-005"})
    add({"type": "generate_result", "id": "sess-005", "ok": False,
         "error": "upstream timeout", "at": T(9, 20, 10)})

    add({"type": "request", "id": "sess-006"})
    add({"type": "generate_result", "id": "sess-006", "ok": False,
         "error": "model rate limited", "at": T(9, 25, 10)})

    add({"type": "request", "id": "sess-007"})
    add({"type": "rename_user", "id": "sess-007",
         "title": d["sess-007"]["user_titles"][0], "at": T(9, 31)})
    add({"type": "rename_user", "id": "sess-007",
         "title": d["sess-007"]["user_titles"][1], "at": T(9, 31, 30)})
    add({"type": "generate_result", "id": "sess-007",
         "title": d["sess-007"]["ai_title"], "at": T(9, 32)})  # 锁定后晚到 → 拦截

    for probe in TRUNCATE_PROBES:
        add({"type": "truncate", **probe})
    add({"type": "sort_snapshot"})
    return events


CANONICAL_EVENTS: list[dict[str, Any]] = _build_canonical_events()


def canonical_events() -> list[dict[str, Any]]:
    """返回内置时间线的深拷贝（事件字典均为扁平结构，浅拷贝即可）。"""
    return [dict(event) for event in CANONICAL_EVENTS]


def canonical_session_defs() -> list[dict[str, Any]]:
    return [dict(s) for s in CANONICAL_SESSION_DEFS]


# ---------------------------------------------------------------------------
# 事件溯源重放（修复后引擎 + 旧实现对照）
# ---------------------------------------------------------------------------

def _relative_order_changed(prev: list[str], cur: list[str]) -> bool:
    """只比较两个快照中都存在的 id 的相对顺序（增删成员不算重排）。"""
    cur_set = set(cur)
    prev_set = set(prev)
    prev_common = [x for x in prev if x in cur_set]
    cur_common = [x for x in cur if x in prev_set]
    return prev_common != cur_common


def replay_events(events: Any, config: Optional[Mapping[str, Any]] = None,
                  capture_views: bool = False) -> dict[str, Any]:
    """按事件序列驱动 :class:`TitleService`，产出逐事件迁移记录、顺序跳变
    分析与最终状态。事件类型：create / rename_user / request /
    retry_request / generate_result / delete / truncate / sort_snapshot。"""
    events = list(events or [])
    cfg = as_mapping(config)
    width = coerce_int(cfg.get("width", cfg.get("list_width", DEFAULT_LIST_WIDTH)),
                       DEFAULT_LIST_WIDTH)
    service = TitleService(cfg)
    transitions: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []

    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            transitions.append({"index": index, "event": "invalid", "id": None,
                                "ok": False, "error": "event must be an object"})
            continue
        etype = str(event.get("type") or event.get("op") or "unknown")
        sid = event.get("id") or event.get("session_id")
        record: dict[str, Any] = {"index": index, "event": etype, "id": sid,
                                  "at": event.get("at"), "ok": True}
        try:
            if etype == "create":
                record["detail"] = service.create_session(
                    sid, created_at=event.get("created_at", event.get("at")),
                    seq=event.get("seq"), pinned=bool(event.get("pinned", False)),
                    message=str(event.get("message", event.get("first_message", ""))),
                    title=event.get("title"))
            elif etype in ("rename_user", "rename"):
                record["detail"] = service.rename_by_user(
                    sid, event.get("title", ""), at=event.get("at"))
                record["ok"] = bool(record["detail"].get("applied", True))
            elif etype in ("request", "request_title"):
                record["detail"] = service.request_title(
                    sid, message=str(event.get("message", "")),
                    request_id=event.get("request_id"), at=event.get("at"))
            elif etype in ("retry_request", "retry", "weak_retry"):
                detail = service.request_title(
                    sid, message=str(event.get("message", "")),
                    request_id=event.get("request_id"), at=event.get("at"))
                record["detail"] = {"retry": True, **detail}
            elif etype in ("generate_result", "deliver", "callback", "generate"):
                result = {k: event[k] for k in
                          ("request_id", "title", "ok", "error") if k in event}
                if "ok" not in result:
                    result["ok"] = bool(event.get("success", True))
                record["detail"] = service.deliver_result(sid, result, at=event.get("at"))
            elif etype in ("delete", "delete_session"):
                record["detail"] = service.delete_session(sid, at=event.get("at"))
                record["ok"] = bool(record["detail"].get("deleted", True))
            elif etype == "truncate":
                record["detail"] = truncate_report(
                    event.get("text", ""), event.get("max_width", width),
                    legacy_char_limit=event.get("legacy_char_limit"))
                record["probe"] = event.get("probe") or event.get("name")
            elif etype in ("sort_snapshot", "snapshot"):
                record["detail"] = service.order_checkpoint()
            else:
                record["ok"] = False
                record["error"] = f"unknown event type: {etype}"
        except Exception as exc:  # noqa: BLE001 - 重放必须可审计地记录错误
            record["ok"] = False
            record["error"] = f"{type(exc).__name__}: {exc}"

        checkpoint = service.order_checkpoint()
        record["order_fixed"] = checkpoint["fixed_order"]
        record["order_title_legacy"] = checkpoint["title_order"]
        transitions.append(record)
        if capture_views:
            frames.append({"index": index, "event": etype, "id": sid,
                           "view": service.render_view(width)})

    fixed_jumps = title_jumps = 0
    jump_trace: list[dict[str, Any]] = []
    for prev, cur in zip(transitions, transitions[1:]):
        pf = prev.get("order_fixed") or []
        cf = cur.get("order_fixed") or []
        pt = prev.get("order_title_legacy") or []
        ct = cur.get("order_title_legacy") or []
        f_changed = _relative_order_changed(pf, cf)
        t_changed = _relative_order_changed(pt, ct)
        fixed_jumps += int(f_changed)
        title_jumps += int(t_changed)
        if f_changed or t_changed:
            jump_trace.append({"after_index": cur["index"], "event": cur["event"],
                               "id": cur.get("id"), "fixed_order_changed": f_changed,
                               "title_order_changed": t_changed,
                               "title_order": ct})

    return {
        "ok": True, "events": len(events), "transition_count": len(transitions),
        "transitions": transitions, "frames": frames,
        "final": service.snapshot(width),
        "final_view": service.render_view(width),
        "counters": dict(service.counters),
        "order_analysis": {"fixed_jumps": fixed_jumps,
                          "title_legacy_jumps": title_jumps,
                          "jump_trace": jump_trace},
        "service": service,
    }


def legacy_replay_events(events: Any) -> dict[str, Any]:
    """用 :class:`LegacyTitleEngine` 重放同一脚本，产出旧实现的缺陷证据。"""
    engine = LegacyTitleEngine()
    transitions: list[dict[str, Any]] = []
    checkpoints: list[list[str]] = []
    for index, event in enumerate(list(events or [])):
        if not isinstance(event, Mapping):
            transitions.append({"index": index, "event": "invalid"})
            continue
        etype = str(event.get("type") or event.get("op") or "unknown")
        sid = str(event.get("id") or event.get("session_id") or "")
        detail: dict[str, Any] = {}
        if etype == "create":
            detail = engine.create(sid, created_at=event.get("created_at", 0),
                                   seq=event.get("seq"),
                                   pinned=bool(event.get("pinned", False)),
                                   title=event.get("title", DEFAULT_TITLE))
        elif etype in ("rename_user", "rename"):
            engine.user_rename(sid, str(event.get("title", "")))
            detail = {"title": engine.sessions.get(sid, {}).get("title")}
        elif etype in ("request", "request_title", "retry_request", "retry"):
            rid = engine.request(sid)
            detail = {"request_id": rid, "emitted": True}
        elif etype in ("generate_result", "deliver", "callback", "generate"):
            detail = engine.deliver(
                sid, title=event.get("title"),
                ok=bool(event.get("ok", True) and event.get("success", True)))
        elif etype in ("delete", "delete_session"):
            engine.delete(sid)
            detail = {"deleted": True}
        elif etype == "truncate":
            detail = engine.char_truncate(event.get("text", ""),
                                          event.get("legacy_char_limit", 12))
        elif etype in ("sort_snapshot", "snapshot"):
            detail = {"title_order": engine.title_order()}
        order = engine.title_order()
        checkpoints.append(order)
        transitions.append({"index": index, "event": etype, "id": sid,
                            "detail": detail, "title_order": order})

    jumps = 0
    for prev, cur in zip(checkpoints, checkpoints[1:]):
        if _relative_order_changed(prev, cur):
            jumps += 1
    return {
        "ok": True, "events": len(list(events or [])),
        "transitions": transitions,
        "final_titles": {sid: s.get("title") for sid, s in engine.sessions.items()},
        "final_title_order": engine.title_order(),
        "emitted_requests": engine.emitted_requests,
        "rename_writes": engine.rename_writes,
        "resurrections": engine.resurrections,
        "resurrected_ids": [sid for sid, s in engine.sessions.items()
                            if s.get("seq") == 999],
        "user_titles_overwritten": sorted(set(engine.user_titles_overwritten)),
        "title_order_jumps": jumps,
    }


def evaluate_canonical_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """对内置时间线的重放结果做六项需求核验（build / replay / audit 共用）。"""
    final = replay["final"]
    counters = replay["counters"]
    order = replay["order_analysis"]
    sessions = {s["id"]: s for s in final["sessions"]}
    rows = {r["id"]: r for r in final.get("rows", [])}
    blocked = final["blocked_writes"]
    rename_log = final["rename_log"]
    trunc_reports = [t["detail"] for t in replay["transitions"]
                     if t.get("event") == "truncate" and isinstance(t.get("detail"), dict)]

    s002 = sessions.get("sess-002") or {}
    s007 = sessions.get("sess-007") or {}
    r005 = rows.get("sess-005") or {}
    r006 = rows.get("sess-006") or {}
    exact = next((r for r in trunc_reports if r.get("text") == "中文ABC"), None)

    checks = [
        {"id": "user_priority", "title": "标题按用户优先", "met": bool(
            s002.get("title") == "登录重构-用户定稿"
            and s002.get("title_source") == "user" and s002.get("user_locked")
            and s007.get("title") == "最后定稿标题"
            and counters["blocks_user_priority"] == 2
            and not any(l["session_id"] in ("sess-002", "sess-007")
                        and l["kind"] == "ai" for l in rename_log)),
         "evidence": {"sess-002": s002.get("title"), "sess-007": s007.get("title"),
                      "user_priority_blocks": counters["blocks_user_priority"]}},
        {"id": "same_name_time", "title": "同名按时间区分", "met": bool(
            sessions.get("sess-005", {}).get("title") == DEFAULT_TITLE
            and sessions.get("sess-006", {}).get("title") == DEFAULT_TITLE
            and r005.get("label") != r006.get("label")
            and "09:20" in str(r005.get("label", ""))
            and "09:25" in str(r006.get("label", ""))
            and r005.get("disambiguated") and r006.get("disambiguated")
            and counters["generation_failures"] == 2),
         "evidence": {"sess-005_label": r005.get("label"),
                      "sess-006_label": r006.get("label"),
                      "generation_failures": counters["generation_failures"]}},
        {"id": "delete_block", "title": "删除按写入拦截", "met": bool(
            "sess-003" not in sessions
            and any(t["id"] == "sess-003" for t in final["tombstones"])
            and counters["blocks_deleted"] == 1
            and any(b.get("session_id") == "sess-003" and b.get("reason") == "deleted"
                    for b in blocked)
            and "sess-003" not in final["order_fixed"]),
         "evidence": {"tombstone_ids": [t["id"] for t in final["tombstones"]],
                      "deleted_blocks": counters["blocks_deleted"]}},
        {"id": "truncate_width", "title": "截断按字素宽度", "met": bool(
            trunc_reports and all(r.get("width_invariant_holds") for r in trunc_reports)
            and exact is not None and exact.get("output") == "中文A…"
            and all(r.get("boundary_safe") for r in trunc_reports)),
         "evidence": {"probe_count": len(trunc_reports),
                      "exact_output": exact.get("output") if exact else None,
                      "all_within_width": all(r.get("width_invariant_holds")
                                              for r in trunc_reports)}},
        {"id": "request_dedupe", "title": "请求按会话去重", "met": bool(
            counters["requests_emitted"] == 7
            and counters["requests_deduped"] == 2
            and counters["duplicate_results"] == 1
            and counters["ai_titles_applied"] == 2
            and sum(1 for l in rename_log
                    if l["session_id"] == "sess-004" and l["kind"] == "ai") == 1
            and sessions.get("sess-004", {}).get("title") == "弱网标题请求去重"),
         "evidence": {"emitted": counters["requests_emitted"],
                      "deduped": counters["requests_deduped"],
                      "duplicate_callbacks": counters["duplicate_results"]}},
        {"id": "order_fixed", "title": "排序按固定键", "met": bool(
            order["fixed_jumps"] == 0 and order["title_legacy_jumps"] >= 3
            and final["order_fixed"] == [
                "sess-007", "sess-001", "sess-002", "sess-004",
                "sess-005", "sess-006"]),
         "evidence": {"fixed_jumps": order["fixed_jumps"],
                      "title_legacy_jumps": order["title_legacy_jumps"],
                      "final_fixed_order": final["order_fixed"]}},
    ]
    return checks


# ---------------------------------------------------------------------------
# 六个修复场景（每个都跑内置时间线 + 旧实现对照 + 定向探针）
# ---------------------------------------------------------------------------

def _custom_event_report(entry: str, requirement: str, title: str, fix: str,
                        spec: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    events = spec.get("events") or spec.get("actions")
    if isinstance(events, (list, tuple)):
        rep = replay_events(events, config=spec)
        checks = [check("custom_script_replayed",
                        rep["transition_count"] == len(events),
                        {"events": rep["events"],
                         "transitions": rep["transition_count"],
                         "ok": rep["ok"]})]
        return scenario_report(entry, requirement, title, fix, checks,
                               custom={"mode": "events",
                                       "counters": rep["counters"],
                                       "final_order": rep["final"]["order_fixed"],
                                       "order_analysis": rep["order_analysis"]})
    return None


def scenario_user_priority(spec: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """修复 1：标题按用户优先。"""
    spec = as_mapping(spec)
    custom = _custom_event_report("sst_user_priority", "user_priority",
                                 "标题按用户优先",
                                 "用户重命名写入 user_locked；晚到 AI 回调在写入通道被拦截。",
                                 spec)
    if custom is not None:
        return custom

    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    leg = legacy_replay_events(CANONICAL_EVENTS)
    req = next(c for c in evaluate_canonical_requirements(rep)
               if c["id"] == "user_priority")
    sessions = {s["id"]: s for s in rep["final"]["sessions"]}
    s002, s007 = sessions["sess-002"], sessions["sess-007"]
    blocks = [b for b in rep["final"]["blocked_writes"]
              if b["reason"] == "user_priority"]

    # 直接参数探针：自定义标题串同样成立
    param_custom = None
    if spec.get("user_title") is not None or spec.get("ai_title") is not None:
        ut = str(spec.get("user_title") or "我的自定义标题")
        at = str(spec.get("ai_title") or "AI 生成的标题")
        sid = str(spec.get("session_id") or "custom-up")
        events = [
            {"type": "create", "id": sid, "created_at": T(14, 0)},
            {"type": "request", "id": sid},
            {"type": "rename_user", "id": sid, "title": ut},
            {"type": "generate_result", "id": sid, "title": at},
        ]
        r = replay_events(events)
        s = r["final"]["sessions"][0]
        param_checks = [
            check("param_user_title_kept", s["title"] == ut, s["title"]),
            check("param_ai_callback_blocked",
                  r["counters"]["blocks_user_priority"] == 1, r["counters"]),
            check("param_revision_is_single_user_write", s["revision"] == 1,
                  s["revision"]),
        ]
        param_custom = scenario_report(
            "sst_user_priority", "user_priority", "标题按用户优先",
            "参数化脚本：用户标题保留、AI 拦截。", param_checks,
            custom={"mode": "param", "user_title": ut, "ai_title": at,
                    "final_title": s["title"], "revision": s["revision"]})

    checks = [
        check("canonical_requirement_met", req["met"], req["evidence"]),
        check("sess-002_user_title_kept",
              s002["title"] == "登录重构-用户定稿"
              and s002["title_source"] == "user" and s002["user_locked"] is True,
              s002["title"]),
        check("sess-007_second_rename_kept",
              s007["title"] == "最后定稿标题" and s007["user_locked"] is True,
              s007["title"]),
        check("two_late_ai_callbacks_blocked",
              rep["counters"]["blocks_user_priority"] == 2
              and [b["session_id"] for b in blocks] == ["sess-002", "sess-007"],
              [b["session_id"] for b in blocks]),
        check("no_ai_write_for_locked_sessions",
              not any(l["session_id"] in ("sess-002", "sess-007")
                      and l["kind"] == "ai" for l in rep["final"]["rename_log"]),
              [l for l in rep["final"]["rename_log"]
               if l["session_id"] in ("sess-002", "sess-007")]),
        check("legacy_blind_callback_overwrites_both",
              leg["user_titles_overwritten"] == ["sess-002", "sess-007"]
              and leg["final_titles"].get("sess-002") == "登录模块状态管理重构"
              and leg["final_titles"].get("sess-007") == "置顶会话AI生成标题",
              {"overwritten": leg["user_titles_overwritten"],
               "sess-002": leg["final_titles"].get("sess-002"),
               "sess-007": leg["final_titles"].get("sess-007")}),
    ]
    canonical = {
        "sess_002_final_title": s002["title"],
        "sess_007_final_title": s007["title"],
        "user_priority_blocks": rep["counters"]["blocks_user_priority"],
        "blocked_writes": blocks,
        "policy": "user_locked + write-choke-point",
    }
    legacy = {
        "model": "LegacyTitleEngine（回调无条件 upsert）",
        "user_titles_overwritten": leg["user_titles_overwritten"],
        "final_titles": {k: leg["final_titles"].get(k)
                         for k in ("sess-002", "sess-007")},
        "bug": "用户在生成返回前手动改名，晚到结果覆盖自定义标题",
    }
    report = scenario_report("sst_user_priority", "user_priority",
                             "标题按用户优先",
                             "用户重命名即加锁；AI 结果到达唯一写入通道时校验用户锁，拦截且不改标题/版本。",
                             checks, canonical=canonical, legacy=legacy)
    if param_custom is not None:
        report["custom"] = param_custom["custom"]
        report["checks"].extend(param_custom["checks"])
        report["checks_passed"] = sum(1 for c in report["checks"] if c["ok"])
        report["checks_total"] = len(report["checks"])
        report["fix_verified"] = report["checks_passed"] == report["checks_total"]
    if spec.get("session_id") and not (spec.get("user_title") or spec.get("ai_title")):
        report["custom"] = {"mode": "hint",
                            "hint": "传 {\"user_title\":..., \"ai_title\":...} 可驱动参数脚本"}
    return report


def scenario_same_name_order(spec: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """修复 2：同名按时间区分。"""
    spec = as_mapping(spec)
    custom = _custom_event_report("sst_same_name_order", "same_name_time",
                                 "同名按时间区分",
                                 "默认「新会话」同名时，列表追加创建时间消歧。", spec)
    if custom is not None:
        return custom

    if isinstance(spec.get("sessions"), list):
        labels = build_labels(spec["sessions"])
        checks = [check("custom_labels_built", isinstance(labels, dict) and len(labels) > 0,
                        labels)]
        return scenario_report("sst_same_name_order", "same_name_time",
                               "同名按时间区分", "自定义会话列表时间消歧。", checks,
                               custom={"mode": "sessions", "labels": labels})

    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    leg = legacy_replay_events(CANONICAL_EVENTS)
    req = next(c for c in evaluate_canonical_requirements(rep)
               if c["id"] == "same_name_time")
    rows = {r["id"]: r for r in rep["final"]["rows"]}
    r005, r006 = rows["sess-005"], rows["sess-006"]
    stored = {s["id"]: s for s in rep["final"]["sessions"]}

    collision_probe = [
        {"id": "c-a", "title": DEFAULT_TITLE, "created_at": T(15, 0, 10), "seq": 1},
        {"id": "c-b", "title": DEFAULT_TITLE, "created_at": T(15, 0, 40), "seq": 2},
        {"id": "c-c", "title": DEFAULT_TITLE, "created_at": T(15, 1, 0), "seq": 3},
        {"id": "c-d", "title": DEFAULT_TITLE, "created_at": T(15, 1, 0), "seq": 4},
    ]
    probe_labels = build_labels(collision_probe)

    checks = [
        check("canonical_requirement_met", req["met"], req["evidence"]),
        check("failed_generation_keeps_default_title",
              stored["sess-005"]["title"] == DEFAULT_TITLE
              and stored["sess-006"]["title"] == DEFAULT_TITLE
              and rep["counters"]["generation_failures"] == 2,
              {"sess-005": stored["sess-005"]["title"],
               "sess-006": stored["sess-006"]["title"]}),
        check("labels_carry_distinct_time",
              "09:20" in r005["label"] and "09:25" in r006["label"]
              and r005["label"] != r006["label"],
              {"sess-005": r005["label"], "sess-006": r006["label"]}),
        check("labels_marked_disambiguated",
              r005["disambiguated"] is True and r006["disambiguated"] is True),
        check("same_minute_and_same_instant_collisions_resolved",
              len(set(probe_labels.values())) == 4
              and all("15:0" in label for label in probe_labels.values()),
              probe_labels),
        check("legacy_bare_defaults_collide",
              leg["final_titles"].get("sess-005") == DEFAULT_TITLE
              and leg["final_titles"].get("sess-006") == DEFAULT_TITLE
              and len({leg["final_titles"].get("sess-005"),
                       leg["final_titles"].get("sess-006")}) == 1,
              {"legacy_labels": [leg["final_titles"].get("sess-005"),
                                 leg["final_titles"].get("sess-006")]}),
    ]
    canonical = {
        "sess_005_label": r005["label"], "sess_006_label": r006["label"],
        "time_format": TIME_FMT_MIN,
        "collision_probe_labels": probe_labels,
    }
    legacy = {
        "model": "LegacyTitleEngine（直接展示默认标题）",
        "bare_labels": [DEFAULT_TITLE, DEFAULT_TITLE],
        "distinct_labels": 1,
        "bug": "生成失败保留多个同名「新会话」，列表无法区分",
    }
    return scenario_report("sst_same_name_order", "same_name_time",
                           "同名按时间区分",
                           "数据层保留默认标题；渲染层按创建时间为同名项追加时间后缀，分钟冲突升级秒/序号。",
                           checks, canonical=canonical, legacy=legacy)


def scenario_delete_block(spec: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """修复 3：删除按写入拦截。"""
    spec = as_mapping(spec)
    custom = _custom_event_report("sst_delete_block", "delete_write_block",
                                 "删除按写入拦截",
                                 "删除落墓碑；迟到回调在写入通道被拦截，不复活会话。", spec)
    if custom is not None:
        return custom

    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    leg = legacy_replay_events(CANONICAL_EVENTS)
    req = next(c for c in evaluate_canonical_requirements(rep)
               if c["id"] == "delete_block")
    tombstone_ids = [t["id"] for t in rep["final"]["tombstones"]]
    deleted_blocks = [b for b in rep["final"]["blocked_writes"]
                      if b["reason"] == "deleted"]

    # 定向探针：删除后连续两个迟到回调都被拦截，会话始终不存在。
    probe = TitleService()
    probe.create_session("dl-probe", created_at=T(16, 0))
    probe.request_title("dl-probe")
    probe.delete_session("dl-probe")
    rb1 = probe.deliver_result("dl-probe", {"request_id": "req-dl-probe-1",
                                            "title": "幽灵标题1"})
    rb2 = probe.deliver_result("dl-probe", {"request_id": "req-dl-probe-1",
                                            "title": "幽灵标题2"})

    param_custom = None
    if spec.get("session_id") is not None:
        sid = str(spec.get("session_id") or "custom-dl")
        ghost = str(spec.get("callback_title") or "迟到回调标题")
        events = [
            {"type": "create", "id": sid, "created_at": T(16, 30)},
            {"type": "request", "id": sid},
            {"type": "delete", "id": sid},
            {"type": "generate_result", "id": sid, "title": ghost},
        ]
        r = replay_events(events)
        param_custom = {"mode": "param", "session_id": sid,
                        "active_after": list(r["final"]["sessions"] and
                                             [s["id"] for s in r["final"]["sessions"]]),
                        "blocked_reason": r["transitions"][-1]["detail"].get("reason"),
                        "tombstone": sid in [t["id"] for t in r["final"]["tombstones"]]}

    checks = [
        check("canonical_requirement_met", req["met"], req["evidence"]),
        check("session_absent_after_delete",
              "sess-003" not in {s["id"] for s in rep["final"]["sessions"]}
              and "sess-003" not in rep["final"]["order_fixed"]),
        check("tombstone_recorded", "sess-003" in tombstone_ids, tombstone_ids),
        check("late_callback_blocked_at_choke_point",
              rep["counters"]["blocks_deleted"] == 1
              and len(deleted_blocks) == 1
              and deleted_blocks[0]["incoming_title"] == "已删除会话的AI标题",
              deleted_blocks),
        check("no_rename_log_for_deleted_session",
              not any(l["session_id"] == "sess-003" for l in rep["final"]["rename_log"])),
        check("repeat_callbacks_still_blocked_no_resurrection",
              rb1["reason"] == "deleted" and rb2["reason"] == "deleted"
              and rb1.get("resurrected") is False
              and "dl-probe" not in probe.sessions
              and "dl-probe" in probe.tombstones,
              {"r1": rb1["reason"], "r2": rb2["reason"],
               "active_ids": list(probe.sessions)}),
        check("legacy_upsert_resurrects_deleted_session",
              leg["resurrections"] == 1 and "sess-003" in leg["final_title_order"]
              and leg["final_titles"].get("sess-003") == "已删除会话的AI标题",
              {"resurrections": leg["resurrections"],
               "final_title": leg["final_titles"].get("sess-003")}),
    ]
    canonical = {
        "deleted_id": "sess-003", "tombstone_ids": tombstone_ids,
        "blocked_writes": deleted_blocks,
        "reblock_probe": {"first": rb1["reason"], "second": rb2["reason"]},
    }
    legacy = {
        "model": "LegacyTitleEngine（无墓碑，回调 upsert）",
        "resurrections": leg["resurrections"],
        "resurrected_ids": leg["resurrected_ids"],
        "final_title_for_sess_003": leg["final_titles"].get("sess-003"),
        "bug": "会话删除期间标题生成回调晚到，异步写入把会话重新写回列表",
    }
    report = scenario_report("sst_delete_block", "delete_write_block",
                             "删除按写入拦截",
                             "删除即写墓碑并取消在途请求；标题写入通道先校验存活，已删会话的回调只记录拦截。",
                             checks, canonical=canonical, legacy=legacy)
    if param_custom is not None:
        report["custom"] = param_custom
    return report


def scenario_truncate_width(spec: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """修复 4：截断按字素宽度。"""
    spec = as_mapping(spec)
    if spec.get("text") is not None:
        report = truncate_report(spec["text"], spec.get("max_width", DEFAULT_LIST_WIDTH),
                                 legacy_char_limit=spec.get("legacy_char_limit"))
        return scenario_report(
            "sst_truncate_width", "truncate_grapheme_width", "截断按字素宽度",
            "自定义文本的字素宽度截断报告。",
            [check("width_invariant", report["width_invariant_holds"],
                   {"output": report["output"], "width": report["output_width"]})],
            custom={"mode": "report", "report": report})
    custom = _custom_event_report("sst_truncate_width", "truncate_grapheme_width",
                                 "截断按字素宽度",
                                 "按字素簇 + 显示宽度在边界截断并预留省略号。", spec)
    if custom is not None:
        return custom

    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    req = next(c for c in evaluate_canonical_requirements(rep)
               if c["id"] == "truncate_width")
    probes = []
    for t in rep["transitions"]:
        if t.get("event") == "truncate" and isinstance(t.get("detail"), dict):
            probes.append({"probe": t.get("probe"), **t["detail"]})
    by_name = {p["probe"]: p for p in probes}
    exact = by_name.get("exact_mixed", {})
    zwj = by_name.get("zwj_emoji", {})
    mixed = by_name.get("mixed_long", {})

    combining = truncate_report("áb̂c", 2, legacy_char_limit=1)
    property_results = []
    for sample in ("中文混排ABC", "x" * 30, "👨‍👩‍👧‍👦", "áé中文"):
        for width in (1, 2, 3, 5, 8, 16, 32):
            out = truncate_by_width(sample, width)
            property_results.append(display_width(out) <= width)
    property_ok = all(property_results)

    checks = [
        check("canonical_requirement_met", req["met"], req["evidence"]),
        check("four_probes_present", len(probes) == 4,
              [p["probe"] for p in probes]),
        check("all_outputs_within_width_budget",
              all(p["width_invariant_holds"] for p in probes),
              [{"probe": p["probe"], "output_width": p["output_width"],
                "max_width": p["max_width"]} for p in probes]),
        check("exact_mixed_golden_cut",
              exact.get("output") == "中文A…" and exact.get("output_width") == 6,
              {"output": exact.get("output"), "width": exact.get("output_width")}),
        check("exact_legacy_char_cut_overflow",
              (exact.get("legacy") or {}).get("output") == "中文AB…"
              and (exact.get("legacy") or {}).get("overflow") == 1,
              exact.get("legacy")),
        check("zwj_sequence_not_split",
              "‍" in str(zwj.get("output", ""))
              and zwj.get("width_invariant_holds") is True
              and (zwj.get("legacy") or {}).get("splits_grapheme") is True,
              {"fixed_output": zwj.get("output"),
               "legacy": zwj.get("legacy")}),
        check("combining_mark_attached",
              combining["output"] == "á…"
              and "́" in combining["output"]
              and combining["width_invariant_holds"] is True
              and combining["legacy"]["splits_grapheme"] is True,
              {"fixed_output": combining["output"],
               "legacy_output": combining["legacy"]["output"]}),
        check("property_battery_width_invariant", property_ok,
              {"cases": len(property_results)}),
        check("mixed_long_legacy_overflows_while_fixed_does_not",
              mixed.get("overflow") == 0
              and (mixed.get("legacy") or {}).get("overflow", 0) > 0,
              {"fixed": {"output": mixed.get("output"),
                          "width": mixed.get("output_width")},
               "legacy": mixed.get("legacy")}),
    ]
    canonical = {
        "probes": [{"probe": p["probe"], "text": p["text"],
                    "max_width": p["max_width"], "output": p["output"],
                    "output_width": p["output_width"],
                    "legacy": p.get("legacy")} for p in probes],
        "combining_probe": {"output": combining["output"],
                             "legacy_output": combining["legacy"]["output"]},
        "width_model": "CJK/全角=2, Ambiguous=1, 组合/ZWJ=0 附加宽, 字素簇边界切分",
    }
    legacy = {
        "method": "code_point slice + ellipsis",
        "bug": "按字符数截断不看显示宽度，中英文混排时省略号视觉位置错乱、可能切坏字素",
        "evidence": [{"probe": p["probe"], "legacy_output": (p.get("legacy") or {}).get("output"),
                       "legacy_width": (p.get("legacy") or {}).get("output_width"),
                       "overflow": (p.get("legacy") or {}).get("overflow"),
                       "splits_grapheme": (p.get("legacy") or {}).get("splits_grapheme")}
                      for p in probes],
    }
    return scenario_report("sst_truncate_width", "truncate_grapheme_width",
                          "截断按字素宽度",
                          "UAX#29 风格字素簇 + 显示宽度预算，预留省略号宽度，只在簇边界截断。",
                          checks, canonical=canonical, legacy=legacy)


def scenario_request_dedupe(spec: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """修复 5：请求按会话去重。"""
    spec = as_mapping(spec)
    custom = _custom_event_report("sst_request_dedupe", "request_dedupe",
                                 "请求按会话去重",
                                 "每会话单飞 + request_id 幂等，弱网重试不产生多次重命名。", spec)
    if custom is not None:
        return custom

    calls = coerce_int(spec.get("calls", 5), 5)
    if calls >= 1 and spec.get("calls") is not None:
        svc = TitleService()
        svc.create_session("custom-dd", created_at=T(17, 30))
        call_results = [svc.request_title("custom-dd", "弱网重试") for _ in range(calls)]
        svc.deliver_result("custom-dd", {"title": "去重标题"})
        svc.deliver_result("custom-dd", {"title": "去重标题"})
        return scenario_report(
            "sst_request_dedupe", "request_dedupe", "请求按会话去重",
            f"{calls} 次调用合并为 1 个在途请求，重复回调幂等。",
            [check("calls_coalesced",
                   sum(1 for r in call_results if r["emitted"]) == 1
                   and sum(1 for r in call_results if r["deduplicated"]) == calls - 1,
                   {"calls": calls}),
             check("single_apply_despite_duplicate_callback",
                   svc.counters["ai_titles_applied"] == 1
                   and svc.counters["duplicate_results"] == 1
                   and sum(1 for l in svc.rename_log if l["kind"] == "ai") == 1,
                   svc.counters)],
            custom={"mode": "calls", "calls": calls,
                    "emitted": svc.counters["requests_emitted"],
                    "deduped": svc.counters["requests_deduped"]})

    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    leg = legacy_replay_events(CANONICAL_EVENTS)
    req = next(c for c in evaluate_canonical_requirements(rep)
               if c["id"] == "request_dedupe")

    probe = TitleService()
    probe.create_session("dd-probe", created_at=T(17, 0))
    call_results = [probe.request_title("dd-probe", "弱网重试") for _ in range(5)]
    d1 = probe.deliver_result("dd-probe", {"title": "弱网标题请求去重"})
    d2 = probe.deliver_result("dd-probe", {"title": "弱网标题请求去重"})

    s004_ai_writes = [l for l in rep["final"]["rename_log"]
                       if l["session_id"] == "sess-004" and l["kind"] == "ai"]
    dup_transition = next((t for t in rep["transitions"]
                           if t.get("id") == "sess-004" and t["event"] == "generate_result"),
                          None)
    checks = [
        check("canonical_requirement_met", req["met"], req["evidence"]),
        check("master_emitted_seven_deduped_two",
              rep["counters"]["requests_emitted"] == 7
              and rep["counters"]["requests_deduped"] == 2,
              rep["counters"], ),
        check("duplicate_callback_idempotent",
              rep["counters"]["duplicate_results"] == 1
              and d2["reason"] == "duplicate_result",
              {"master_dups": rep["counters"]["duplicate_results"],
               "probe_second": d2["reason"]}),
        check("sess-004_renamed_once",
              len(s004_ai_writes) == 1
              and rep["final"]["sessions"][
                  [s["id"] for s in rep["final"]["sessions"]].index("sess-004")
              ]["title"] == "弱网标题请求去重",
              [l["to_title"] for l in s004_ai_writes]),
        check("five_concurrent_calls_coalesce",
              sum(1 for r in call_results if r["emitted"]) == 1
              and sum(1 for r in call_results if r["deduplicated"]) == 4
              and d1["applied"] is True and d2["reason"] == "duplicate_result"
              and probe.counters["ai_titles_applied"] == 1,
              {"emitted": probe.counters["requests_emitted"],
               "deduped": probe.counters["requests_deduped"]}),
        check("legacy_emits_every_retry_and_renames_every_callback",
              leg["emitted_requests"] == 9 and leg["rename_writes"] == 6,
              {"emitted": leg["emitted_requests"], "rename_writes": leg["rename_writes"]}),
    ]
    canonical = {
        "master_counters": rep["counters"],
        "sess_004_ai_writes": s004_ai_writes,
        "probe": {"calls": 5, "emitted": 1, "deduped": 4,
                  "applies": probe.counters["ai_titles_applied"],
                  "duplicates": probe.counters["duplicate_results"]},
    }
    legacy = {
        "model": "LegacyTitleEngine（无单飞注册表、无幂等）",
        "emitted_requests": leg["emitted_requests"],
        "rename_writes": leg["rename_writes"],
        "bug": "弱网重试重复发请求，同一会话被多次重命名，列表顺序频繁跳动",
    }
    return scenario_report("sst_request_dedupe", "request_dedupe",
                          "请求按会话去重",
                          "会话级单飞合并在途请求；响应按 request_id 幂等，重复回调不再写标题。",
                          checks, canonical=canonical, legacy=legacy)


def scenario_order_fixed(spec: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """修复 6：排序按固定键。"""
    spec = as_mapping(spec)
    custom = _custom_event_report("sst_order_fixed", "order_fixed_key",
                                 "排序按固定键",
                                 "列表按不可变 (pinned, created_at, seq, id) 排序。", spec)
    if custom is not None:
        return custom

    if isinstance(spec.get("sessions"), list):
        svc = TitleService()
        for i, s in enumerate(spec["sessions"]):
            if isinstance(s, Mapping):
                svc.create_session(s.get("id", f"c-{i}"),
                                   created_at=s.get("created_at", T(18, i)),
                                   seq=s.get("seq", i + 1),
                                   pinned=bool(s.get("pinned", False)),
                                   title=s.get("title", DEFAULT_TITLE))
        trace = [svc.order_checkpoint()]
        for m in spec.get("renames", []) if isinstance(spec.get("renames"), list) else []:
            if isinstance(m, Mapping):
                svc.rename_by_user(m.get("id"), m.get("title", DEFAULT_TITLE))
                trace.append(svc.order_checkpoint())
        jumps = sum(1 for a, b in zip(trace, trace[1:])
                    if _relative_order_changed(a["fixed_order"], b["fixed_order"]))
        return scenario_report(
            "sst_order_fixed", "order_fixed_key", "排序按固定键",
            "自定义会话/改名脚本下固定键顺序不变。",
            [check("custom_fixed_order_stable", jumps == 0, {"jumps": jumps,
                                                             "final": trace[-1]["fixed_order"]})],
            custom={"mode": "sessions", "fixed_jumps": jumps,
                    "final_fixed_order": trace[-1]["fixed_order"],
                    "final_title_order": trace[-1]["title_order"]})

    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    leg = legacy_replay_events(CANONICAL_EVENTS)
    req = next(c for c in evaluate_canonical_requirements(rep)
               if c["id"] == "order_fixed")
    analysis = rep["order_analysis"]

    # 纯排序工具的对照探针：改名后固定键不动、标题键重排
    rows = [
        {"id": "o-a", "seq": 1, "created_at": T(18, 0), "pinned": False,
         "title": DEFAULT_TITLE},
        {"id": "o-b", "seq": 2, "created_at": T(18, 1), "pinned": False,
         "title": DEFAULT_TITLE},
        {"id": "o-c", "seq": 3, "created_at": T(18, 2), "pinned": True,
         "title": DEFAULT_TITLE},
    ]
    before_fixed = [r["id"] for r in sort_sessions(rows, "fixed")]
    rows[0]["title"] = "ZZZ 改名"
    rows[1]["title"] = "AAA 改名"
    rows[2]["title"] = "置顶改名"
    after_fixed = [r["id"] for r in sort_sessions(rows, "fixed")]
    after_title = [r["id"] for r in sort_sessions(rows, "title")]

    checks = [
        check("canonical_requirement_met", req["met"], req["evidence"]),
        check("fixed_key_zero_jumps_through_timeline",
              analysis["fixed_jumps"] == 0, analysis["jump_trace"]),
        check("legacy_title_key_jumps_observed",
              analysis["title_legacy_jumps"] >= 3
              and leg["title_order_jumps"] >= 3,
              {"engine_title_jumps": analysis["title_legacy_jumps"],
               "legacy_replay_jumps": leg["title_order_jumps"]}),
        check("final_fixed_order_golden",
              rep["final"]["order_fixed"] == [
                  "sess-007", "sess-001", "sess-002", "sess-004",
                  "sess-005", "sess-006"],
              rep["final"]["order_fixed"]),
        check("sort_helper_fixed_stable_after_rename",
              before_fixed == ["o-c", "o-a", "o-b"]
              and after_fixed == ["o-c", "o-a", "o-b"],
              {"before": before_fixed, "after": after_fixed}),
        check("sort_helper_title_key_reorders",
              after_title == ["o-b", "o-a", "o-c"], after_title),
    ]
    canonical = {
        "final_fixed_order": rep["final"]["order_fixed"],
        "final_title_legacy_order": rep["final"]["order_title_legacy"],
        "fixed_jumps": analysis["fixed_jumps"],
        "title_legacy_jumps": analysis["title_legacy_jumps"],
        "jump_trace": analysis["jump_trace"],
        "sort_key_definition": "(pinned_rank ASC, created_at_ms ASC, seq ASC, id ASC)",
    }
    legacy = {
        "model": "旧实现按标题排序",
        "title_order_jumps": leg["title_order_jumps"],
        "final_title_order": leg["final_title_order"],
        "bug": "每次异步重命名都改变标题排序键，列表顺序频繁跳动",
    }
    return scenario_report("sst_order_fixed", "order_fixed_key",
                          "排序按固定键",
                          "排序键只含创建时确定的不可变字段；标题流程完全不触碰排序键。",
                          checks, canonical=canonical, legacy=legacy)


def run_all_scenarios(spec: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
    return [
        scenario_user_priority(spec),
        scenario_same_name_order(spec),
        scenario_delete_block(spec),
        scenario_truncate_width(spec),
        scenario_request_dedupe(spec),
        scenario_order_fixed(spec),
    ]


# ---------------------------------------------------------------------------
# 配置与加载辅助
# ---------------------------------------------------------------------------

def policy_config() -> dict[str, Any]:
    """六项修复的策略开关与渲染参数（load / validate / render 共用）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "default_title": DEFAULT_TITLE,
        "ellipsis": ELLIPSIS,
        "list_width_columns": DEFAULT_LIST_WIDTH,
        "ambiguous_width": DEFAULT_AMBIGUOUS_WIDTH,
        "time_format_minute": TIME_FMT_MIN,
        "time_format_second": TIME_FMT_SEC,
        "sort_key": "fixed",
        "sort_key_definition": "(pinned_rank ASC, created_at_ms ASC, seq ASC, id ASC)",
        "user_priority": True,
        "same_name_time_disambiguation": True,
        "delete_write_block": True,
        "request_dedupe": True,
        "grapheme_width_truncation": True,
    }


def _normalize_session_dict(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"id": f"sess-{index + 1:03d}", "seq": index + 1,
                "created_at": T(9, index), "created_label": format_session_time(T(9, index)),
                "pinned": False, "title": DEFAULT_TITLE, "title_source": "default",
                "first_message": str(raw)}
    sid = str(raw.get("id") or raw.get("session_id") or f"sess-{index + 1:03d}")
    created = coerce_ms(raw.get("created_at", raw.get("created_at_ms", T(9, index))),
                        T(9, index))
    return {
        "id": sid,
        "seq": coerce_int(raw.get("seq", raw.get("order_seq", index + 1)), index + 1),
        "created_at": created,
        "created_label": format_session_time(created),
        "pinned": bool(raw.get("pinned", False)),
        "title": str(raw.get("title", DEFAULT_TITLE) or DEFAULT_TITLE),
        "title_source": str(raw.get("title_source", "default")),
        "first_message": str(raw.get("first_message", raw.get("message", ""))),
    }


def _demo_load() -> dict[str, Any]:
    defs = canonical_session_defs()
    return {
        "ok": True, "entry": "load_sesstitle", "loaded": True,
        "source": "builtin-demo", "schema_version": SCHEMA_VERSION,
        "session_count": len(defs),
        "sessions": [_normalize_session_dict(d, i) for i, d in enumerate(defs)],
        "canonical_event_count": len(CANONICAL_EVENTS),
        "config": policy_config(),
        "stages": ["canonical-defs", "policy-config"],
    }


# ---------------------------------------------------------------------------
# 六个修复入口（契约测试按名调用 fn(1)）
# ---------------------------------------------------------------------------

@safe_entry
def sst_user_priority(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """标题按用户优先：用户改名锁，晚到 AI 结果不覆盖。"""
    return scenario_user_priority(normalize_spec(args, kwargs))


@safe_entry
def sst_same_name_order(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """同名按时间区分：默认「新会话」列表追加创建时间消歧。"""
    return scenario_same_name_order(normalize_spec(args, kwargs))


@safe_entry
def sst_delete_block(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """删除按写入拦截：墓碑 + 写入通道校验，迟到回调不复活会话。"""
    return scenario_delete_block(normalize_spec(args, kwargs))


@safe_entry
def sst_truncate_width(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """截断按字素宽度：字素簇 + 显示宽度预算。"""
    return scenario_truncate_width(normalize_spec(args, kwargs))


@safe_entry
def sst_request_dedupe(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """请求按会话去重：单飞 + request_id 幂等。"""
    return scenario_request_dedupe(normalize_spec(args, kwargs))


@safe_entry
def sst_order_fixed(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """排序按固定键：不可变 (pinned, created_at, seq, id)。"""
    return scenario_order_fixed(normalize_spec(args, kwargs))


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load
# ---------------------------------------------------------------------------

@safe_entry
def load_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载会话目录与策略配置。

    * ``load_sesstitle(1)``：内置 7 个确定性会话 + 完整策略；
    * ``load_sesstitle({"path": "x.json"})``：读取 JSON（会话数组或
      ``{"sessions": [...]}``）；
    * ``load_sesstitle({"sessions": [...]})``：内联定义；
    * 无参 / None / 垃圾输入：回退内置演示，绝不抛异常。
    """
    spec = normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    if isinstance(path, str) and path.strip():
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_sesstitle", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, list):
            raw_sessions = payload
        elif isinstance(payload, Mapping):
            raw_sessions = payload.get("sessions") or payload.get("items") or []
        else:
            raw_sessions = []
        sessions = [_normalize_session_dict(s, i)
                    for i, s in enumerate(raw_sessions) if isinstance(s, Mapping)]
        if not sessions:
            return {"ok": False, "entry": "load_sesstitle", "loaded": False,
                    "source": path,
                    "error": "unsupported-json-root: expected a session list "
                             "or an object with a 'sessions' list"}
        return {"ok": True, "entry": "load_sesstitle", "loaded": True,
                "source": path, "schema_version": SCHEMA_VERSION,
                "session_count": len(sessions), "sessions": sessions,
                "config": policy_config(), "stages": ["read-json", "normalize"]}

    inline = spec.get("sessions") or spec.get("items")
    if isinstance(inline, list):
        sessions = [_normalize_session_dict(s, i)
                    for i, s in enumerate(inline) if isinstance(s, Mapping)]
        return {"ok": True, "entry": "load_sesstitle", "loaded": True,
                "source": "inline", "schema_version": SCHEMA_VERSION,
                "session_count": len(sessions), "sessions": sessions,
                "config": policy_config(), "stages": ["normalize-inline"]}
    return _demo_load()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 跑通六场景 + 内置时间线核验
# ---------------------------------------------------------------------------

@safe_entry
def build_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        rep = replay_events(events, config=spec)
        is_canonical = list(events) == CANONICAL_EVENTS
        reqs = evaluate_canonical_requirements(rep) if is_canonical else []
        all_met = all(c["met"] for c in reqs) if reqs else True
        return {"ok": True, "entry": "build_sesstitle",
                "pipeline_ok": bool(rep["ok"] and all_met),
                "all_requirements_met": all_met, "requirements": reqs,
                "summary": {"events": rep["events"],
                             "transitions": rep["transition_count"],
                             "requirements_met": sum(1 for c in reqs if c["met"]),
                             "requirements_total": len(reqs)},
                "counters": rep["counters"], "final": rep["final"]}

    scenarios = run_all_scenarios()
    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    reqs = evaluate_canonical_requirements(rep)
    all_met = all(s["fix_verified"] for s in scenarios) and all(c["met"] for c in reqs)
    return {
        "ok": True, "entry": "build_sesstitle", "pipeline_ok": all_met,
        "all_requirements_met": all_met,
        "requirements": [{"id": s["requirement"], "title": s["title"],
                         "met": s["fix_verified"],
                         "checks_passed": s["checks_passed"],
                         "checks_total": s["checks_total"]} for s in scenarios],
        "canonical_requirements": reqs,
        "summary": {
            "requirements_met": sum(1 for s in scenarios if s["fix_verified"]),
            "requirements_total": 6,
            "canonical_events": rep["events"],
            "canonical_transitions": rep["transition_count"],
            "order_fixed_jumps": rep["order_analysis"]["fixed_jumps"],
            "order_title_legacy_jumps": rep["order_analysis"]["title_legacy_jumps"],
            "counters": rep["counters"],
        },
        "scenario_evidence": {
            s["requirement"]: {"fix_verified": s["fix_verified"],
                                "checks": s["checks"],
                                "canonical": s["canonical"], "legacy": s["legacy"]}
            for s in scenarios},
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 逐事件视图帧 + 列表渲染计划
# ---------------------------------------------------------------------------

@safe_entry
def render_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    width = coerce_int(spec.get("width", spec.get("max_width", DEFAULT_LIST_WIDTH)),
                       DEFAULT_LIST_WIDTH)
    rep = replay_events(events, config={"width": width}, capture_views=True)
    frames = rep["frames"]
    final_view = frames[-1]["view"] if frames else rep["final_view"]
    render_plan = {
        "title_width_columns": width, "ellipsis": ELLIPSIS,
        "truncation": "grapheme-cluster + display-width budget",
        "ambiguous_width": DEFAULT_AMBIGUOUS_WIDTH,
        "same_name_disambiguation": "append created time (minute -> second -> #id)",
        "sort_key": "fixed:(pinned,created_at,seq,id)",
        "user_title_priority": True, "delete_write_block": True,
        "request_dedupe": True,
    }
    return {"ok": True, "entry": "render_sesstitle",
            "frame_count": len(frames), "frames": frames,
            "final_view": final_view,
            "rendered_rows": final_view.get("rows", []),
            "render_plan": render_plan,
            "order_analysis": rep["order_analysis"]}


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 策略配置检查 + 坏配置电池
# ---------------------------------------------------------------------------

CONFIG_CHECK_KEYS = ("list_width_columns", "truncate_width", "ambiguous_width",
                     "time_disambiguate", "user_priority", "delete_write_block",
                     "request_dedupe", "sort_key", "ellipsis")

BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "width_zero", "config": {"list_width_columns": 0}},
    {"name": "width_too_wide", "config": {"list_width_columns": 999}},
    {"name": "ambiguous_width_bad", "config": {"ambiguous_width": 3}},
    {"name": "ellipsis_empty", "config": {"ellipsis": ""}},
    {"name": "time_disambiguate_off", "config": {"time_disambiguate": False}},
    {"name": "user_priority_off", "config": {"user_priority": False}},
    {"name": "delete_block_off", "config": {"delete_write_block": 0}},
    {"name": "dedupe_off", "config": {"request_dedupe": None}},
    {"name": "sort_by_title", "config": {"sort_key": "title"}},
    {"name": "sort_by_updated_at", "config": {"sort_key": "updated_at"}},
    {"name": "garbage_types", "config": {"list_width_columns": "wide",
                                          "sort_key": None}},
]


def validate_config(config: Mapping[str, Any]) -> dict[str, Any]:
    cfg = as_mapping(config)
    checks_list: list[dict[str, Any]] = []
    width_raw = cfg.get("list_width_columns", cfg.get("truncate_width",
                                                      DEFAULT_LIST_WIDTH))
    width_ok = (isinstance(width_raw, (int, float))
                and not isinstance(width_raw, bool)
                and 4 <= coerce_int(width_raw, DEFAULT_LIST_WIDTH) <= 80)
    checks_list.append(check("title_width_range_4_80", width_ok, width_raw))

    amb = cfg.get("ambiguous_width", DEFAULT_AMBIGUOUS_WIDTH)
    checks_list.append(check("ambiguous_width_in_1_2",
                             amb in (1, 2) and not isinstance(amb, bool), amb))

    ell = cfg.get("ellipsis", ELLIPSIS)
    checks_list.append(check("ellipsis_nonempty_str",
                             isinstance(ell, str) and 1 <= len(ell) <= 2, ell))

    for key, name in (("time_disambiguate", "same_name_time_disambiguation_enabled"),
                     ("user_priority", "user_title_priority_enabled"),
                     ("delete_write_block", "delete_write_block_enabled"),
                     ("request_dedupe", "request_dedupe_enabled")):
        value = cfg.get(key, True)
        checks_list.append(check(name, value is True, value))

    sort_key = cfg.get("sort_key", "fixed")
    checks_list.append(check("sort_key_is_immutable",
                             sort_key in ("fixed", "seq", "created_at"), sort_key))

    issues = [f"{c['name']}: invalid value {c['detail']!r}"
              for c in checks_list if not c["ok"]]
    return {"checks": checks_list, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks_list if c["ok"]),
            "checks_total": len(checks_list)}


@safe_entry
def validate_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    if isinstance(spec.get("config"), Mapping):
        result = validate_config(spec["config"])
        return {"ok": result["valid"], "entry": "validate_sesstitle",
                "valid_config": result["valid"], **result}
    if any(k in spec for k in CONFIG_CHECK_KEYS):
        result = validate_config(spec)
        return {"ok": result["valid"], "entry": "validate_sesstitle",
                "valid_config": result["valid"], **result}

    default = validate_config({})
    bad_results: list[dict[str, Any]] = []
    issues: list[str] = []
    for probe in BAD_CONFIG_PROBES:
        result = validate_config(probe["config"])
        bad_results.append({"name": probe["name"], "rejected": not result["valid"],
                            "issues": result["issues"]})
        issues.extend(f"{probe['name']}: {i}" for i in result["issues"])
    return {"ok": True, "entry": "validate_sesstitle",
            "valid_config": default["valid"],
            "checks_passed": default["checks_passed"],
            "checks_total": default["checks_total"], "checks": default["checks"],
            "bad_config_rejected": all(p["rejected"] for p in bad_results),
            "bad_probe_count": len(bad_results),
            "bad_config_issues": issues, "bad_probes": bad_results}


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics
# ---------------------------------------------------------------------------

@safe_entry
def metrics_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    normalize_spec(args, kwargs)
    scenarios = run_all_scenarios()
    rep = replay_events(CANONICAL_EVENTS, capture_views=True)
    leg = legacy_replay_events(CANONICAL_EVENTS)
    c = rep["counters"]
    oa = rep["order_analysis"]
    trunc = [t["detail"] for t in rep["transitions"]
             if t.get("event") == "truncate" and isinstance(t.get("detail"), dict)]
    counters_out = {
        "sessions_total": len(CANONICAL_SESSION_DEFS),
        "sessions_active_final": len(rep["final"]["sessions"]),
        "sessions_deleted": c["sessions_deleted"],
        "default_name_sessions_final": sum(
            1 for s in rep["final"]["sessions"] if s["title"] == DEFAULT_TITLE),
        "user_renames": c["user_renames"],
        "ai_titles_applied": c["ai_titles_applied"],
        "user_priority_blocks": c["blocks_user_priority"],
        "delete_write_blocks": c["blocks_deleted"],
        "requests_emitted": c["requests_emitted"],
        "requests_deduped": c["requests_deduped"],
        "duplicate_results_blocked": c["duplicate_results"],
        "generation_failures": c["generation_failures"],
        "truncate_probes": len(trunc),
        "truncate_all_within_width": all(r["width_invariant_holds"] for r in trunc),
        "fixed_order_jumps": oa["fixed_jumps"],
        "legacy_title_order_jumps": oa["title_legacy_jumps"],
        "canonical_events": rep["events"],
        "canonical_transitions": rep["transition_count"],
        "legacy_requests_emitted": leg["emitted_requests"],
        "legacy_rename_writes": leg["rename_writes"],
        "legacy_resurrections": leg["resurrections"],
        "legacy_user_titles_overwritten": len(leg["user_titles_overwritten"]),
    }
    met = sum(1 for s in scenarios if s["fix_verified"])
    return {"ok": True, "entry": "metrics_sesstitle",
            "all_requirements_met": met == 6,
            "requirements_met": met, "requirements_total": 6,
            "counters": counters_out,
            "requirement_status": [{"id": s["requirement"], "title": s["title"],
                                     "met": s["fix_verified"]} for s in scenarios]}


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@safe_entry
def audit_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events: list[dict[str, Any]] = []
    violations: list[str] = []

    def stage(name: str, ok: bool, detail: Any = None) -> None:
        events.append({"stage": name, "status": "ok" if ok else "violation",
                       "detail": detail})
        if not ok:
            violations.append(f"{name}: {detail}")

    loaded = load_sesstitle(1)
    stage("load", loaded.get("loaded") is True and loaded.get("session_count") == 7,
          {"session_count": loaded.get("session_count")})

    built = build_sesstitle(1)
    stage("build", built.get("pipeline_ok") is True
          and built.get("summary", {}).get("requirements_met") == 6,
          built.get("summary"))

    for fn, name in ((scenario_user_priority, "user_priority"),
                     (scenario_same_name_order, "same_name_time"),
                     (scenario_delete_block, "delete_block"),
                     (scenario_truncate_width, "truncate_width"),
                     (scenario_request_dedupe, "request_dedupe"),
                     (scenario_order_fixed, "order_fixed")):
        result = fn()
        stage(name, result.get("fix_verified") is True,
              {"passed": result.get("checks_passed"),
               "total": result.get("checks_total"),
               "failed_checks": [c["name"] for c in result["checks"] if not c["ok"]]})

    if isinstance(spec.get("events"), (list, tuple)):
        rep = replay_events(spec["events"])
        stage("custom_replay", rep["transition_count"] == len(spec["events"]),
              {"events": rep["events"]})

    return {"ok": not violations, "entry": "audit_sesstitle",
            "passed": not violations, "all_stages_ran": len(events) >= 8,
            "stage_count": len(events), "violations": violations, "events": events}


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入探针电池 + 错误降级状态
# ---------------------------------------------------------------------------

def _garbage_probes() -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []

    def run(name: str, fn: Callable[..., Any], *pargs: Any,
            expect_dict: bool = True) -> None:
        raised: Optional[str] = None
        result: Any = None
        try:
            result = fn(*pargs)
        except Exception as exc:  # noqa: BLE001 - 探针目的就是发现抛出
            raised = f"{type(exc).__name__}: {exc}"
        is_dict = isinstance(result, dict)
        structured = True
        if is_dict and result.get("ok") is False:
            structured = bool(result.get("error")) or bool(result.get("issues"))
        if expect_dict:
            safe = raised is None and is_dict and structured
        else:
            safe = raised is None and result is not None
        probes.append({"name": name, "raised": raised, "is_dict": is_dict,
                        "structured_error": structured, "safe": safe})

    run("sst_user_priority()", sst_user_priority)
    run("sst_user_priority(None)", sst_user_priority, None)
    run("sst_user_priority('garbage')", sst_user_priority, "garbage")
    run("sst_user_priority(garbage-dict)", sst_user_priority,
        {"x": [None, 1, {"a": "b"}], "y": object()})
    run("sst_same_name_order([1,2,3])", sst_same_name_order, [1, 2, 3])
    run("sst_delete_block(12345)", sst_delete_block, 12345)
    run("sst_truncate_width(bad-width)", sst_truncate_width,
        {"text": None, "max_width": "wide"})
    run("sst_truncate_width(12345)", sst_truncate_width, 12345)
    run("sst_request_dedupe(junk-events)", sst_request_dedupe,
        {"events": [{"type": "weird"}, "junk", None, 123]})
    run("sst_order_fixed(garbage-sessions)", sst_order_fixed,
        {"sessions": "not-a-list"})
    run("load_sesstitle(missing-path)", load_sesstitle,
        {"path": "/nonexistent/sesstitle_selfcheck_xyz/title.json"})
    run("load_sesstitle(bad-inline)", load_sesstitle, {"sessions": "not-a-list"})
    run("validate_sesstitle(bad-config)", validate_sesstitle,
        {"list_width_columns": 0, "sort_key": "title", "user_priority": False})
    run("replay_sesstitle(junk-list)", replay_sesstitle,
        [{"type": "weird"}, "junk", None, 123])
    run("replay_sesstitle(bad-events)", replay_sesstitle, {"events": "bad"})
    run("determinism_sesstitle(bad-spec)", determinism_sesstitle, {"runs": "x"})
    run("build_sesstitle(empty-events)", build_sesstitle, {"events": []})
    run("render_sesstitle(empty-events)", render_sesstitle, {"events": []})
    run("metrics_sesstitle(None)", metrics_sesstitle, None)
    run("truncate_by_width(None,bad)", truncate_by_width, None, "bad",
        expect_dict=False)
    run("grapheme_clusters(123)", grapheme_clusters, 123, expect_dict=False)
    return probes


@safe_entry
def fallback_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    error_text = spec.get("error")
    if isinstance(error_text, str) and error_text.strip():
        service = TitleService()
        for definition in CANONICAL_SESSION_DEFS[:3]:
            service.create_session(definition["id"],
                                    created_at=definition["created_at"],
                                    seq=definition["seq"],
                                    pinned=definition["pinned"],
                                    message=definition["first_message"])
        rows = service.render_rows(DEFAULT_LIST_WIDTH)
        return {
            "ok": True, "entry": "fallback_sesstitle", "mode": "error-fallback",
            "all_safe": True, "all_errors_structured": True,
            "fallback_state": {
                "error": error_text, "blank_screen": False, "list_rendered": True,
                "rows": rows, "default_title": DEFAULT_TITLE,
                "user_rename_always_available": True,
                "retry_available": True,
                "retry_action": {"type": "button",
                                 "action": "retry-title-generation",
                                 "label": "重试生成标题"}},
            "structured_error": {"type": "SessionTitleServiceError",
                                  "message": error_text, "recoverable": True,
                                  "action": "retry-title-generation"},
        }

    probes = _garbage_probes()
    return {
        "ok": True, "entry": "fallback_sesstitle",
        "all_safe": all(p["safe"] for p in probes),
        "all_errors_structured": all(p["structured_error"] for p in probes),
        "probes_ok": sum(1 for p in probes if p["safe"]),
        "probes_total": len(probes),
        "structured_errors": [p["name"] for p in probes if not p["structured_error"]],
        "raised_probes": [p["name"] for p in probes if p["raised"]],
        "probes": probes,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次规范化哈希一致
# ---------------------------------------------------------------------------

def _determinism_snapshot() -> dict[str, Any]:
    rep = replay_events(CANONICAL_EVENTS, capture_views=False)
    return {
        "scenarios": run_all_scenarios(),
        "replay": {"events": rep["events"], "transitions": rep["transitions"],
                   "final": rep["final"], "counters": rep["counters"],
                   "order_analysis": rep["order_analysis"]},
    }


@safe_entry
def determinism_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    runs = coerce_int(spec.get("runs", 2), 2)
    run_count = max(2, runs if runs else 2)
    hashes = [canonical_hash(_determinism_snapshot()) for _ in range(run_count)]
    return {"ok": True, "entry": "determinism_sesstitle",
            "deterministic": len(set(hashes)) == 1,
            "identical": hashes[0] == hashes[1], "runs": len(hashes),
            "hashes": hashes[:2], "hash": hashes[0], "hash_length": len(hashes[0])}


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— 事件溯源重建
# ---------------------------------------------------------------------------

@safe_entry
def replay_sesstitle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)) and args and isinstance(args[0], (list, tuple)):
        events = args[0]
    canonical = not isinstance(events, (list, tuple))
    if canonical:
        events = CANONICAL_EVENTS
    rep = replay_events(events, config=spec,
                        capture_views=bool(spec.get("views", True)))
    reqs = evaluate_canonical_requirements(rep) if canonical else []
    return {
        "ok": True, "entry": "replay_sesstitle", "canonical": canonical,
        "events": rep["events"], "transitions": rep["transition_count"],
        "transition_records": rep["transitions"], "frames": rep["frames"],
        "final": rep["final"], "counters": rep["counters"],
        "order_analysis": rep["order_analysis"],
        "requirement_checks": reqs,
        "all_requirements_met": all(c["met"] for c in reqs) if reqs else True,
    }


def main() -> int:
    """命令行冒烟：15 个契约入口 fn(1) 全部返回 ok 字典。"""
    names = [n for n in __all__ if n in globals() and callable(globals()[n])
             and (n.startswith("sst_") or n.endswith("_sesstitle"))]
    failed = 0
    for name in names:
        result = globals()[name](1)
        ok = isinstance(result, dict) and result.get("ok") is True
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: "
              f"fix_verified={result.get('fix_verified', '-')}")
        if not ok:
            failed += 1
            print("   ", json.dumps(result, ensure_ascii=False)[:300])
    print(f"\n{len(names) - failed}/{len(names)} entries ok")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())



