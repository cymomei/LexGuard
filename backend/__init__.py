"""律盾智审后端。"""

import os

# 仅接受调用方显式提供的进程配置，避免 PyMilvus 和 FastMCP 在导入时另行加载文件。
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["FASTMCP_ENV_FILE"] = os.devnull
