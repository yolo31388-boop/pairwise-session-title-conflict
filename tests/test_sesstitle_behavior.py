"""会话标题冲突六项修复的行为回归测试。

与 ``tests/test_sesstitle.py`` 的契约测试（只断言 fn(1) 非 None）不同，
本文件按用户描述的六类缺陷逐条断言真实语义与证据，所有数值均来自
``ai/sesstitle.py`` 的确定性内置时间线。
"""

import json
from pathlib import Path

import pytest

import ai.sesstitle as sst


ENTRIES = [
    "sst_user_priority", "sst_same_name_order", "sst_delete_block",
    "sst_truncate_width", "sst_request_dedupe", "sst_order_fixed",
    "load_sesstitle", "build_sesstitle", "render_sesstitle",
    "validate_sesstitle", "metrics_sesstitle", "audit_sesstitle",
    "fallback_sesstitle", "determinism_sesstitle", "replay_sesstitle",
]


# ---------------------------------------------------------------------------
# 0. 契约入口：15 个函数 fn(1) 都返回 ok 字典，六个场景全部核验通过
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_every_entry_returns_ok_dict_on_one(name):
    result = getattr(sst, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, result


@pytest.mark.parametrize("name", [
    "sst_user_priority", "sst_same_name_order", "sst_delete_block",
    "sst_truncate_width", "sst_request_dedupe", "sst_order_fixed",
])
def test_six_scenarios_all_checks_pass(name):
    report = getattr(sst, name)(1)
    assert report["fix_verified"] is True
    assert report["checks_total"] == report["checks_passed"]
    assert all(c["ok"] for c in report["checks"])
    assert report["legacy"], "每个场景都应给出旧实现对照证据"


def test_entries_tolerate_garbage_without_raising():
    for name, arg in [
        ("sst_user_priority", object()),
        ("sst_same_name_order", {"sessions": "bad"}),
        ("sst_delete_block", [1, 2]),
        ("sst_truncate_width", {"max_width": "wide"}),
        ("sst_request_dedupe", {"events": "nope"}),
        ("sst_order_fixed", 42),
        ("load_sesstitle", {"path": "/nonexistent/sst_xyz/title.json"}),
        ("validate_sesstitle", {"sort_key": "title"}),
        ("replay_sesstitle", {"events": [None, "junk", 123]}),
    ]:
        result = getattr(sst, name)(arg)
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# 4. 截断按字素宽度
# ---------------------------------------------------------------------------

def test_grapheme_segmentation_basics():
    assert sst.grapheme_clusters("中文") == ["中", "文"]
    assert sst.grapheme_clusters("abc") == ["a", "b", "c"]
    # 分解形式 é = e + U+0301 必须是一个字素簇
    assert sst.grapheme_clusters("é") == ["é"]
    # ZWJ emoji 家庭序列是一个簇
    family = "👨‍👩‍👧‍👦"
    assert sst.grapheme_clusters(family) == [family]
    # 区域指示符国旗成对
    assert sst.grapheme_clusters("🇨🇳") == ["🇨🇳"]
    # emoji 肤色修饰符附着
    assert sst.grapheme_clusters("👍🏽") == ["👍🏽"]


def test_display_width_cjk_is_two():
    assert sst.display_width("中") == 2
    assert sst.display_width("ABC") == 3
    assert sst.display_width("中文ABC") == 7
    assert sst.display_width("é") == 1  # 组合记号不占宽


def test_truncate_golden_cases():
    # 中文ABC @ 6 列：省略号占 1 列，内容预算 5 → 中(2)文(2)A(1)
    assert sst.truncate_by_width("中文ABC", 6) == "中文A…"
    assert sst.display_width(sst.truncate_by_width("中文ABC", 6)) == 6
    # 纯 ASCII
    assert sst.truncate_by_width("ABCDE", 4) == "ABC…"
    # 纯 CJK 窄预算
    assert sst.truncate_by_width("中英文", 3) == "中…"
    # 不超长时原样返回、不加省略号
    assert sst.truncate_by_width("短句", 20) == "短句"


def test_truncate_never_exceeds_width_and_cuts_at_cluster_boundary():
    samples = ["会话标题超长：中英文混排 MixedTitle 截断测试", "x" * 40,
               "👨‍👩‍👧‍👦家庭", "áb̂c中文"]
    for text in samples:
        for width in (1, 2, 3, 5, 8, 12, 24, 40):
            out = sst.truncate_by_width(text, width)
            assert sst.display_width(out) <= width, (text, width, out)
            report = sst.truncate_report(text, width)
            assert report["width_invariant_holds"]
            assert report["boundary_safe"]


def test_truncate_keeps_combining_mark_attached():
    out = sst.truncate_by_width("áb̂c", 2)
    assert out == "á…"
    assert "́" in out
    report = sst.truncate_report("áb̂c", 2, legacy_char_limit=1)
    assert report["legacy"]["output"] == "a…"
    assert report["legacy"]["splits_grapheme"] is True


def test_truncate_keeps_zwj_emoji_sequence_intact():
    text = "👨‍👩‍👧‍👦家庭组合"
    out = sst.truncate_by_width(text, 4)
    assert "‍" in out  # 没有把 ZWJ 序列切开
    assert out.endswith("…")
    report = sst.truncate_report(text, 4, legacy_char_limit=2)
    assert report["output"] == "👨‍👩‍👧‍👦…"
    assert report["legacy"]["splits_grapheme"] is True


def test_legacy_char_truncation_overflow_in_mixed_layout():
    report = sst.truncate_report("中文ABC", 6, legacy_char_limit=4)
    assert report["output"] == "中文A…"
    assert report["legacy"]["output"] == "中文AB…"
    assert report["legacy"]["output_width"] == 7
    assert report["legacy"]["overflow"] == 1
    assert report["overflow"] == 0


def test_sst_truncate_width_custom_dict_path():
    result = sst.sst_truncate_width({"text": "中文ABC", "max_width": 6})
    assert result["custom"]["mode"] == "report"
    assert result["custom"]["report"]["output"] == "中文A…"


# ---------------------------------------------------------------------------
# 1. 标题按用户优先
# ---------------------------------------------------------------------------

def test_user_rename_locks_and_late_ai_callback_does_not_overwrite():
    svc = sst.TitleService()
    svc.create_session("s1", created_at=sst.T(9, 5))
    svc.request_title("s1", "重构登录模块")
    rename = svc.rename_by_user("s1", "我的自定义标题")
    assert rename["applied"] is True
    assert svc.sessions["s1"].user_locked is True
    assert svc.sessions["s1"].revision == 1

    late = svc.deliver_result("s1", {"title": "AI 生成的标题"})
    assert late["applied"] is False
    assert late["blocked"] is True
    assert late["reason"] == "user_priority"
    assert svc.sessions["s1"].title == "我的自定义标题"
    assert svc.sessions["s1"].title_source == "user"
    assert svc.sessions["s1"].revision == 1  # AI 写入未发生，版本不增
    assert svc.blocked_writes[-1]["incoming_title"] == "AI 生成的标题"


def test_user_priority_scenario_evidence():
    r = sst.sst_user_priority(1)
    assert r["fix_verified"] is True
    c = r["canonical"]
    assert c["sess_002_final_title"] == "登录重构-用户定稿"
    assert c["sess_007_final_title"] == "最后定稿标题"
    assert c["user_priority_blocks"] == 2
    assert r["legacy"]["user_titles_overwritten"] == ["sess-002", "sess-007"]


def test_user_priority_custom_param_script():
    r = sst.sst_user_priority({"user_title": "用户定稿X", "ai_title": "AI标题Y"})
    assert r["fix_verified"] is True
    assert r["custom"]["final_title"] == "用户定稿X"
    assert r["custom"]["revision"] == 1


# ---------------------------------------------------------------------------
# 2. 同名按时间区分
# ---------------------------------------------------------------------------

def test_build_labels_appends_created_time_for_duplicate_defaults():
    sessions = [
        {"id": "a", "title": sst.DEFAULT_TITLE, "created_at": sst.T(9, 20), "seq": 5},
        {"id": "b", "title": sst.DEFAULT_TITLE, "created_at": sst.T(9, 25), "seq": 6},
        {"id": "c", "title": "独立标题", "created_at": sst.T(9, 30), "seq": 7},
    ]
    labels = sst.build_labels(sessions)
    assert labels["a"] == "新会话（12-01 09:20）"
    assert labels["b"] == "新会话（12-01 09:25）"
    assert labels["c"] == "独立标题"  # 唯一同名组不加时间


def test_build_labels_resolves_same_minute_and_same_instant():
    sessions = [
        {"id": "a", "title": sst.DEFAULT_TITLE, "created_at": sst.T(15, 0, 10), "seq": 1},
        {"id": "b", "title": sst.DEFAULT_TITLE, "created_at": sst.T(15, 0, 40), "seq": 2},
        {"id": "c", "title": sst.DEFAULT_TITLE, "created_at": sst.T(15, 1, 0), "seq": 3},
        {"id": "d", "title": sst.DEFAULT_TITLE, "created_at": sst.T(15, 1, 0), "seq": 4},
    ]
    labels = sst.build_labels(sessions)
    assert len(set(labels.values())) == 4
    assert all("15:0" in v for v in labels.values())


def test_same_name_scenario_canonical_labels():
    r = sst.sst_same_name_order(1)
    assert r["fix_verified"] is True
    labels = r["canonical"]["sess_005_label"]
    assert labels == "新会话（12-01 09:20）"
    assert r["canonical"]["sess_006_label"] == "新会话（12-01 09:25）"
    assert r["legacy"]["distinct_labels"] == 1  # 旧实现两个同名无法区分


# ---------------------------------------------------------------------------
# 3. 删除按写入拦截
# ---------------------------------------------------------------------------

def test_delete_tombstone_blocks_late_callback_and_no_resurrection():
    svc = sst.TitleService()
    svc.create_session("d1", created_at=sst.T(10, 0))
    req = svc.request_title("d1")
    assert req["emitted"] is True
    deleted = svc.delete_session("d1")
    assert deleted["deleted"] is True
    assert deleted["cancelled_request_id"] == req["request_id"]
    assert "d1" not in svc.sessions
    assert "d1" in svc.tombstones

    first = svc.deliver_result("d1", {"request_id": req["request_id"], "title": "幽灵标题"})
    second = svc.deliver_result("d1", {"request_id": req["request_id"], "title": "幽灵标题2"})
    assert first["reason"] == "deleted" and first["blocked"] is True
    assert second["reason"] == "deleted"
    assert "d1" not in svc.sessions  # 没有复活
    assert svc.counters["blocks_deleted"] == 2
    assert len(svc.blocked_writes) == 2


def test_delete_scenario_legacy_resurrects():
    r = sst.sst_delete_block(1)
    assert r["fix_verified"] is True
    assert r["canonical"]["deleted_id"] == "sess-003"
    assert r["legacy"]["resurrections"] == 1
    assert r["legacy"]["final_title_for_sess_003"] == "已删除会话的AI标题"


# ---------------------------------------------------------------------------
# 5. 请求按会话去重
# ---------------------------------------------------------------------------

def test_request_dedupe_single_flight_and_idempotent_response():
    svc = sst.TitleService()
    svc.create_session("q1", created_at=sst.T(12, 0))
    calls = [svc.request_title("q1", "弱网重试") for _ in range(5)]
    assert sum(1 for c in calls if c["emitted"]) == 1
    assert sum(1 for c in calls if c["deduplicated"]) == 4
    rid = calls[0]["request_id"]

    first = svc.deliver_result("q1", {"request_id": rid, "title": "去重标题"})
    duplicate = svc.deliver_result("q1", {"request_id": rid, "title": "去重标题"})
    assert first["applied"] is True
    assert duplicate["reason"] == "duplicate_result"
    assert svc.counters["requests_emitted"] == 1
    assert svc.counters["requests_deduped"] == 4
    assert svc.counters["duplicate_results"] == 1
    assert len([l for l in svc.rename_log if l["kind"] == "ai"]) == 1


def test_dedupe_scenario_master_counts_and_legacy_contrast():
    r = sst.sst_request_dedupe(1)
    assert r["fix_verified"] is True
    c = r["canonical"]["master_counters"]
    assert c["requests_emitted"] == 7
    assert c["requests_deduped"] == 2
    assert c["duplicate_results"] == 1
    assert r["legacy"]["emitted_requests"] == 9
    assert r["legacy"]["rename_writes"] == 6


def test_dedupe_custom_calls_path():
    r = sst.sst_request_dedupe({"calls": 3})
    assert r["fix_verified"] is True
    assert r["custom"]["emitted"] == 1
    assert r["custom"]["deduped"] == 2


# ---------------------------------------------------------------------------
# 6. 排序按固定键
# ---------------------------------------------------------------------------

def test_fixed_sort_key_immune_to_renames():
    sessions = [
        {"id": "a", "seq": 1, "created_at": sst.T(18, 0), "pinned": False, "title": "新会话"},
        {"id": "b", "seq": 2, "created_at": sst.T(18, 1), "pinned": False, "title": "新会话"},
        {"id": "c", "seq": 3, "created_at": sst.T(18, 2), "pinned": True, "title": "新会话"},
    ]
    before = [s["id"] for s in sst.sort_sessions(sessions, "fixed")]
    assert before == ["c", "a", "b"]  # 置顶 c 在最前，其余按创建时间
    sessions[0]["title"] = "ZZZ 改名"
    sessions[1]["title"] = "AAA 改名"
    sessions[2]["title"] = "置顶改名"
    after = [s["id"] for s in sst.sort_sessions(sessions, "fixed")]
    assert after == before  # 标题变化不影响固定键顺序
    title_order = [s["id"] for s in sst.sort_sessions(sessions, "title")]
    assert title_order == ["b", "a", "c"]  # 旧的按标题排序会跳动


def test_order_scenario_zero_fixed_jumps():
    r = sst.sst_order_fixed(1)
    assert r["fix_verified"] is True
    assert r["canonical"]["fixed_jumps"] == 0
    assert r["canonical"]["final_fixed_order"] == [
        "sess-007", "sess-001", "sess-002", "sess-004", "sess-005", "sess-006"]
    assert r["canonical"]["title_legacy_jumps"] >= 3


# ---------------------------------------------------------------------------
# 端到端：内置时间线重放 / 渲染 / 构建 / 审计 / 确定性
# ---------------------------------------------------------------------------

def test_replay_canonical_timeline_all_requirements_met():
    rp = sst.replay_sesstitle(1)
    assert rp["canonical"] is True
    assert rp["events"] == 33
    assert rp["transitions"] == 33
    assert all(c["met"] for c in rp["requirement_checks"])
    assert rp["all_requirements_met"] is True
    c = rp["counters"]
    assert c["sessions_created"] == 7
    assert c["sessions_deleted"] == 1
    assert c["user_renames"] == 3
    assert c["blocks_user_priority"] == 2
    assert c["blocks_deleted"] == 1
    assert c["generation_failures"] == 2
    assert rp["order_analysis"]["fixed_jumps"] == 0
    assert rp["order_analysis"]["title_legacy_jumps"] == 3


def test_render_produces_frames_and_correct_rows():
    rd = sst.render_sesstitle(1)
    assert rd["frame_count"] == 33
    rows = {r["id"]: r for r in rd["rendered_rows"]}
    assert len(rows) == 6  # sess-003 已删除
    assert rows["sess-005"]["label"] == "新会话（12-01 09:20）"
    assert rows["sess-006"]["label"] == "新会话（12-01 09:25）"
    long_row = rows["sess-001"]
    assert long_row["truncated"] is True
    assert long_row["display_title"] == "会话标题异步生成与冲突…"
    assert long_row["shown_width"] <= long_row["max_width"]
    # 固定顺序：置顶 sess-007 第一
    assert [r["id"] for r in rd["rendered_rows"]][0] == "sess-007"


def test_build_aggregates_six_requirements():
    b = sst.build_sesstitle(1)
    assert b["pipeline_ok"] is True
    assert b["all_requirements_met"] is True
    assert b["summary"]["requirements_met"] == 6
    assert b["summary"]["requirements_total"] == 6
    assert len(b["scenario_evidence"]) == 6
    for evidence in b["scenario_evidence"].values():
        assert evidence["fix_verified"] is True


def test_validate_default_and_bad_battery():
    v = sst.validate_sesstitle(1)
    assert v["valid_config"] is True
    assert v["checks_passed"] == v["checks_total"] == 8
    assert v["bad_config_rejected"] is True
    assert v["bad_probe_count"] == 11
    assert len(v["bad_config_issues"]) >= 10
    bad = sst.validate_sesstitle({"list_width_columns": 0, "sort_key": "title"})
    assert bad["ok"] is False and bad["valid_config"] is False
    good = sst.validate_sesstitle({"list_width_columns": 30})
    assert good["ok"] is True and good["valid_config"] is True


def test_metrics_counts_are_coherent():
    m = sst.metrics_sesstitle(1)
    assert m["all_requirements_met"] is True
    assert m["requirements_met"] == 6
    c = m["counters"]
    assert c["sessions_total"] == 7
    assert c["sessions_active_final"] == 6
    assert c["user_priority_blocks"] == 2
    assert c["delete_write_blocks"] == 1
    assert c["requests_deduped"] == 2
    assert c["fixed_order_jumps"] == 0
    assert c["truncate_all_within_width"] is True
    assert c["legacy_resurrections"] == 1


def test_audit_eight_stages_clean():
    a = sst.audit_sesstitle(1)
    assert a["passed"] is True
    assert a["stage_count"] == 8
    assert a["all_stages_ran"] is True
    assert a["violations"] == []
    assert all(e["status"] == "ok" for e in a["events"])


def test_fallback_garbage_battery_all_safe():
    f = sst.fallback_sesstitle(1)
    assert f["all_safe"] is True
    assert f["probes_ok"] == f["probes_total"] == 21
    assert f["structured_errors"] == []
    assert f["raised_probes"] == []
    err = sst.fallback_sesstitle({"error": "标题服务不可用"})
    assert err["mode"] == "error-fallback"
    assert err["fallback_state"]["blank_screen"] is False
    assert err["fallback_state"]["retry_available"] is True


def test_determinism_hash_stable():
    d = sst.determinism_sesstitle(1)
    assert d["deterministic"] is True
    assert d["identical"] is True
    assert len(d["hash"]) == 64
    assert d["hashes"][0] == d["hashes"][1]


def test_load_from_json_path_and_inline(tmp_path):
    path = tmp_path / "sessions.json"
    path.write_text(json.dumps({
        "sessions": [
            {"id": "z1", "created_at": sst.T(8, 0), "title": "文件会话", "pinned": True},
            {"id": "z2", "created_at": sst.T(8, 5)},
        ]
    }, ensure_ascii=False), encoding="utf-8")
    loaded = sst.load_sesstitle({"path": str(path)})
    assert loaded["ok"] is True
    assert loaded["session_count"] == 2
    assert loaded["sessions"][0]["title"] == "文件会话"
    assert loaded["sessions"][0]["pinned"] is True

    missing = sst.load_sesstitle({"path": str(tmp_path / "nope.json")})
    assert missing["ok"] is False and missing["error"]

    inline = sst.load_sesstitle({"sessions": [{"id": "i1", "title": "内联"}]})
    assert inline["source"] == "inline" and inline["session_count"] == 1
    assert sst.load_sesstitle(1)["session_count"] == 7


def test_replay_custom_event_list_positionally():
    events = [
        {"type": "create", "id": "c1", "created_at": sst.T(7, 0)},
        {"type": "rename_user", "id": "c1", "title": "自定义"},
    ]
    rp = sst.replay_sesstitle(events)
    assert rp["canonical"] is False
    assert rp["events"] == 2 and rp["transitions"] == 2
    assert rp["final"]["sessions"][0]["title"] == "自定义"
