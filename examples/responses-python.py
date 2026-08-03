from __future__ import annotations

import os

import httpx


gateway_key = os.environ["AMG_API_KEY"]
response = httpx.post(
    "http://127.0.0.1:8000/v1/responses",
    headers={"Authorization": f"Bearer {gateway_key}"},
    json={
        "model": "auto",
        "input": "分析这个 Python 报错并给出修复建议",
        "amg": {
            "profile": "balanced",
            "max_estimated_cost_usd": 1.0,
        },
        "stream": False,
    },
    timeout=600,
)
response.raise_for_status()
print(response.json())
