# cc-objshard-lab

对象分片上传与完整性链（系统与存储）基线。

- 栈：Tornado 6.4.2 + 多页 HTML + 顶栏靛青胶囊 + SQLite
- 登录：admin / admin123（写口）；observer / admin123（只读）
- 端口：15300
- 主链：桶册登记 → 分片会话 → 分片落盘 → ETag链核验 → 合并完成 → 生命周期策略 → 出站签发

页面：桶册登记、分片会话、分片落盘、ETag链核验、合并完成、生命周期策略、出站签发。

```powershell
cd claude-workspace/cc-objshard-lab
docker compose up -d --build
```

浏览器打开 http://127.0.0.1:15300/login

自检：

```powershell
cd claude-workspace/scripts
python _baseline_thickness.py cc-objshard-lab
python _smoke_lab_access.py --dir ..\cc-objshard-lab
```

宿主测试（需 pytest）：

```powershell
cd claude-workspace/cc-objshard-lab
$env:PYTHONPATH = "backend"
python -m pytest tests -q
```

切口：分片会话、落盘摘要、组合 ETag、合并字节与生命周期中止/到期可在现有七页上继续加规则，不必另起编解码或区段映射。

## 合并期标称片长锁（MRG-RUN）

- 单一事实源：`backend/services/partlock.py`。分片会话策略附页、合并完成卡片、分片落盘详情三处一律读 `partlock.view()/board()`，禁止各自回读 `shard_session.part_size`。
- 合并进行中（`merge_complete.status = 进行中`）时，标称片长锁死为启动合并时捕获的原值（如 `MRG-RUN` 的 8MB），任何改参一律驳回并提示“合并进行中，拒绝修改标称片长”。
- 合并收口（`已合并/待出站/已完成/已签发`）后，锁才原子迁移，新片长方可生效；“合并进行中”与“新片长已生效”标记互斥。
- 并发保护：改参走 `BEGIN IMMEDIATE` + 版本号/期望值 CAS，两路并发只有一路生效，另一路返回冲突，绝不互相覆盖片长主行。
- 热修：合并校验经 `services/hotpatch.py` 原子替换（`POST /api/shard/hotpatch`），不停服；片长锁不依赖校验实现，热修期间锁定结论不变。
- 验收测试：`tests/test_partlock.py`（失败测甲/乙、并发争用、热修压测零失败）。

```text
GET  /api/partlock/board[?merge_no=|session_no=]     三面共享视图
POST /api/partlock/change  {merge_no, part_size, expected_size?, expected_revision?}
POST /api/shard/hotpatch   {action: install|rollback|restore}
```

