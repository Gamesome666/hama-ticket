"""公共契约层：backend 与 agent_service 共享的数据模型、事件契约、本体定义、LLM 网关。

这个包是**唯一事实源**，两个服务都只读引用，禁止各自复制一份模型。
"""

__all__ = ["config", "db", "models", "events", "ontology", "ai_contract", "llm"]
