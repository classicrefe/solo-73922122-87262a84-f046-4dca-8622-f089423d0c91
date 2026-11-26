"""配置：数据库路径与演示数据开关，均可由环境变量覆盖。"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# 本地默认放在项目 data/ 下；Docker 中通过 MAKEUP_DB_PATH=/data/makeup.db 覆盖
DB_PATH = Path(os.getenv("MAKEUP_DB_PATH", str(BASE_DIR / "data" / "makeup.db")))

# 为 1 时，首次启动且库为空会写入一个可直接在 /docs 演示的示例班
SEED_DEMO = os.getenv("MAKEUP_SEED_DEMO", "0") == "1"
