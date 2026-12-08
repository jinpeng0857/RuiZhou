"""简单检查项目必要文件和文件夹是否存在；不会触发网络请求、解析模型或向量库。

原有技术备注（保留供进一步查阅）：
No network calls or model download; check project directories.
"""
from pathlib import Path

paths = [
    "config/pipeline.yaml", "src/qy_rag/ingestion/chunk_pipeline.py",
    "src/qy_rag/agent/graph.py",
    "src/qy_rag/api/main.py", "data", "data/assets/pages",
]
for path in paths:
    print(("OK" if Path(path).exists() else "MISSING"), path)
