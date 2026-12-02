"""分批申赎 · 高水位业绩费回测台账。

包结构：
- config：运行环境与 SQLite 路径；
- units：净值/费额单位约定与精确分数序列化；
- errors：业务退回异常；
- db：SQLite schema、连接与写事务；
- schemas：FastAPI 请求/回执模型；
- ledger：申赎、结费、赎回的核心记账逻辑；
- main：FastAPI 路由与 /docs。
"""

__version__ = "1.0.0"
