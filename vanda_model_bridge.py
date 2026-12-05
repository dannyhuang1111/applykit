"""本地微調模型佔位 —— 原版呼叫開發者自己訓練的 MLX LoRA，發佈版沒有那個權重。

ask_vanda_model() 一律丟 RuntimeError，呼叫端的 try/except 會自動降級到
Ollama 或純規則，所以不需要改任何呼叫處。

想接自己的本地模型就實作這支的 ask_vanda_model()。
"""


def ask_vanda_model(prompt: str, max_tokens: int = 256) -> str:
    raise RuntimeError("本機沒有微調模型，降級到 Ollama 或規則")


def is_available() -> bool:
    return False
