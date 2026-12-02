# pairwise-session-title-conflict

## 领域

应用开发

## 主题

会话标题生成与重命名冲突

## 说明

标题按用户优先、删除按写入拦截、请求按会话去重。

## 目录

- `ai/__init__.py`
- `ai/sesstitle.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_sesstitle.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 实现与自检（B 侧交付）

`ai/sesstitle.py` 已从 15 个 `NotImplementedError` 桩实现为纯标准库的
会话标题冲突引擎（约 1300 行），六条修复均为真实语义而非返回桩数据：

| 症状 | 入口 | 修复语义 |
| --- | --- | --- |
| 手动改名被晚到的 AI 结果覆盖 | `sst_user_priority` | 用户重命名写入 `user_locked`；`TitleService.deliver_result` 唯一写入通道拦截锁定会话的 AI 回调，标题/修订号不变 |
| 生成失败后多个「新会话」同名难辨 | `sst_same_name_order` | 数据层保留默认标题；`build_labels` 对同名组追加创建时间（`新会话（12-01 09:20）`），同分钟升级秒、同时刻追加 `#id` |
| 删除期间回调写入并复活会话 | `sst_delete_block` | 删除写 `tombstones` 并取消在途请求；写入通道先校验存活，迟到回调只记 `blocked_writes`，绝不重建 |
| 按字符截断、中英混排省略号错位 | `sst_truncate_width` | UAX#29 风格字素簇（组合符/ZWJ emoji/国旗对/韩文）+ 显示宽度（CJK 全角 2 列），预留省略号宽度，只在簇边界截断 |
| 弱网重复请求导致多次重命名、顺序跳动 | `sst_request_dedupe` | 会话级单飞注册表合并在途请求；响应按 `request_id` 幂等，重复回调不产生第二次重命名 |
| 重命名后列表顺序频繁跳动 | `sst_order_fixed` | 排序键恒为不可变 `(pinned, created_at, seq, id)`；标题/来源/版本不参与排序 |

模块内置一条 33 事件的确定性时间线（7 个会话，把六个冲突编进同一因果
脚本），`replay_sesstitle` 可事件溯源重放并输出逐事件迁移、固定/标题两种
排序的跳变计数与六项需求核验；每个 `sst_*` 入口在 `fn(1)` 时返回
`fix_verified`、逐条 `checks`、修复后证据与 `LegacyTitleEngine` 旧实现
对照证据；字典参数（`events`/`user_title`/`text`/`calls`/`sessions` 等）
驱动真实引擎脚本。另有 load/build/render/validate/metrics/audit/
fallback/determinism/replay 九个生命周期入口，全部 `*args, **kwargs`
容错，垃圾输入不抛异常，两次规范化 SHA-256 一致。

验证：

```bash
python -m pytest -q                      # 15 契约 + 53 行为用例，68 passed
python tests/test_sesstitle_behavior.py  # 行为回归（pytest 收集）
python /home/zhangfeng/feedback/sesstitle_selfcheck/behavior_check.py
                                         # 独立标准库自检，74 项 ALL PASS
python ai/sesstitle.py                   # 15 入口 fn(1) 冒烟
```

`pytest.ini` 配置 `pythonpath = .`，保证从任意工作目录用绝对路径调用
pytest 时都能导入 `ai` 包。
