# Contributing

1. 不要提交 `.env`、SQLite 数据库、真实请求或 API Key。
2. 修改路由算法时，必须增加对应的单元测试和 `evals/routing_cases.yaml` 案例。
3. 运行：

```bash
python -m compileall -q app scripts tests
pytest -q
python scripts/evaluate_router.py
```

4. 模型能力值应标明依据，并优先使用项目自己的任务评测结果校准。
5. 安全门槛、危险操作识别或确认流程的修改需要说明潜在误放行和误拦截影响。
