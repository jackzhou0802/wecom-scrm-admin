# -*- coding: utf-8 -*-
"""wecom-admin · 企微 SCRM 阶段一垂直切片：企微接入配置模块。

启动入口：python run.py
- 从环境变量读取 HOST/PORT（默认 127.0.0.1:8000）
- 必须先设置 SCRM_KEK（32 字节 base64），否则启动即报错
"""
import os

import uvicorn

if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app.main:app", host=host, port=port, reload=False)
