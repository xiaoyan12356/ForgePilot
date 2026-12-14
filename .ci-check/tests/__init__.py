"""测试包。

存在 __init__.py 是为了让 mypy 把 tests.* 识别为同一个包 ——
否则 tests/fixtures/db.py 会被当成两个模块名（fixtures.db 与 tests.fixtures.db）。
"""
