# Contributing to Sandrone Radio (CH 0713)

## 安全与红线
1. **绝不提交私有资源或密钥**：不提交个人曲库音频、人声录音、参考音、OAuth 凭证、`.env`、`secrets/`、SQLite 数据库、生产母带或任何个人歌单数据。
2. **离线可测原则**：所有 CI 与本地测试必须在 `DEEPSEEK_PROVIDER=fixture`、无外网付费 API、无 GPU 的条件下通过。
3. **不把预览当正式**：任何 `publishable=false` 的测试音色或 `audition` 样带不得绕过 `preflight_production_plan` 进入生产 `published_days`。

## 本地提交前检查
```bash
npm run typecheck && npm test && npm run build
python -m pytest -q tests_py/
RADIO_SERVER_ROOT="$PWD" python tools/tts/test_pipeline.py
python scripts/verify_stage_media.py
```
