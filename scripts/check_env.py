"""检查本地运行条件：Python 依赖、Java、OpenDataLoader 命令及 MinerU 命令是否就绪。
只检查存在性，不加载大型模型。

原有技术备注（保留供进一步查阅）：
Checks core local parser dependencies without loading models.
"""
from importlib.util import find_spec
import shutil

CORE = ("pymupdf", "opendataloader_pdf", "pydantic", "langchain_core")
OPTIONAL = ("transformers", "langchain_qdrant", "ftfy")

def main():
    """逐项打印必需与可选依赖的安装情况，返回非零码表示核心依赖缺失。
    """
    failed=[]
    for name in CORE:
        found=find_spec(name) is not None
        print(f"{'OK' if found else 'MISSING'}  {name}")
        if not found: failed.append(name)
    for name in OPTIONAL:
        print(f"{'OK' if find_spec(name) else 'OPTIONAL MISSING'}  {name}")
    for name in ("java", "opendataloader-pdf", "mineru-kit"):
        print(f"{'OK' if shutil.which(name) else 'NOT ON PATH'}  {name}")
    return 1 if failed else 0

if __name__ == "__main__": raise SystemExit(main())
