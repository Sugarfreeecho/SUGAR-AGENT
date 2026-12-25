# 修复前端 dist 与源码不同步（1.5.9，版本号不变）

日期：2026-12-25
涉及：`app/templates/dist/`、`frontend/index.html`、`frontend/src/shell-body.html`、`docs/CHANGELOG-2026-12-25-前端dist重建.md`

## 现象

拉到 `ec9187f`（`feat(restart): gate request_restart with one-time permission approval card`）后，
`python scripts/check_frontend_dist_sync.py` 报 dist 与源码不同步：

- 已提交的 `app/templates/dist/index.html` 引用 `assets/main-D0SC3BMj.js`
- 用当前 `frontend/src` 全新构建产出的是 `assets/main-BfdDxEX2.js`
- 二者 `index.html` 唯一差异是该 script 的 chunk 名

上游该提交改了 `frontend/src/app/modules/runtime-lifecycle.js` 与 `frontend/src/styles/app.css`，
但提交里的 dist 不是由这份源码构建的，导致钩子校验（全新 Vite 构建逐字节比对）必然失败。

## 处理

1. `python scripts/update_frontend_version.py`：版本戳 `v5.20261224` → `v5.20261225`（3 处）
2. `cd frontend && npm run build`：重新生成 `app/templates/dist/`
   - 删除 `assets/main-D0SC3BMj.js`（`main-BCZH_CI9.css` 未变）
   - 新增 `assets/main-BfdDxEX2.js`
   - `index.html` 资源引用与版本戳更新
3. `python scripts/check_frontend_dist_sync.py` → **Frontend dist is in sync.**
4. 提交并推送；`packaging` 版本号保持 **1.5.9** 不变

## 验证

- `check_frontend_dist_sync.py` 通过
- `python -m compileall app plugins` 通过（未涉及 Python 改动）
- 推送后主仓 `master` 与 `origin/master` 对齐（ahead/behind 0/0）
