"""仓库脚本包。

声明为包而不是散装目录，是为了让 ``scripts/ci/`` 下的门禁脚本能被单测直接
导入（``from scripts.ci import check_redlines``），从而对**判定逻辑**本身
做单元测试，而不是只能整脚本跑一遍看退出码。
"""
