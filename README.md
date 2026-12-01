# pairwise-command-palette-complete

## 领域

应用开发

## 主题

命令面板过滤与选中跟随

## 说明

过滤按增量化、选中按可视跟随、结果按注册顺序。

## 目录

- `web/__init__.py`
- `web/cmdpalette.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_cmdpalette.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
