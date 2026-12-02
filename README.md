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
