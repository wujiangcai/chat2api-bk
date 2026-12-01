# 前端冻结说明（web_dist）

## 结论

生产环境 `47.85.43.14` 的后台界面由 **`/opt/chatgpt2api-bk/web_dist/`** 提供，不是 `web/out`，也不是 `web/`。

- 挂载逻辑：`api/support.py` → `WEB_DIST_DIR = BASE_DIR / "web_dist"` → `resolve_web_asset()`
- `web/` 只是历史源码，线上不读取它
- `web_dist/` 在 `.gitignore` 中（构建产物不入库），**这是唯一的线上界面来源**

因此：**只要 `web_dist/` 不丢，界面就不会坏**；反过来，仓库里的 `web/` 怎么改都不影响线上。

## 快照记录

| 项目 | 值 |
|---|---|
| 快照时间 | 2026-12-01 13:29:43 (CST) |
| 产物包 | `web_dist_20261201_132943.tar.gz`（1.4 MB） |
| 产物 SHA256 | `7e0e3819c9c9d037d0445dc2f580ad17f5ac4d483b6dea4ab987f0408edd11ee` |
| 源码包 | `web_src_20261201_132943.tar.gz`（132 KB） |
| 源码 SHA256 | `1ed5f8b7fa183eedf2e9095d9ed29258d26ad02db87fa40ad8311d10849881ed` |

存放位置（两处互为备份）：

- 服务器：`/opt/chatgpt2api-bk/backups/`
- 本机：`Desktop/项目/归档/02-沉睡项目/_backups/chatgpt2api-web/`（在 git 仓库之外，不会被提交）

两份文件的 SHA256 已实测一致。

## 恢复步骤

线上界面异常时，用快照回滚：

```bash
cd /opt/chatgpt2api-bk
TS=20261201_132943
tar tzf backups/web_dist_$TS.tar.gz | head        # 先确认包内容
mv web_dist web_dist.broken_$(date +%Y%m%d_%H%M%S)
tar xzf backups/web_dist_$TS.tar.gz               # 还原出 web_dist/
systemctl restart chatgpt2api
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8001/
```

`web_dist/` 是纯静态资源，无需构建、无需 node 环境。

## 已知瑕疵（不影响使用）

`web_dist/` 里存在少量**文件名带反斜杠**的条目，例如：

```
web_dist/404\index.html
web_dist/accounts\index.html
```

这是历史上从 Windows 直接拷贝留下的产物。正常路径的 `web_dist/404/index.html`、`web_dist/accounts/index.html` 同时存在且可用，所以路由正常。**不要**为了"清理"去删除它们，删除反而可能让某些静态请求 404。

## 源码已与线上对齐（2026-12-01）

仓库 `web/` 已按线上 `web_dist` 对应的源码**全量对齐**，`diff -rq` 残差为 0：

| 类别 | 内容 |
|---|---|
| 覆盖（10 个） | `image-composer/results/sidebar`、`image/page`、`layout`、`image-lightbox`、`top-nav`、`api.ts`、`request.ts`、`store/image-conversations.ts` |
| 补入（3 个） | `settings/components/{base-url-card, proxy-settings-card, proxy-settings}.tsx` |
| 移除（2 个） | `lib/download-image.ts`、`lib/friendly-error.ts`（线上源码未引用，属旧版残留） |

对齐后 `npm run build` 实测：**编译成功、TypeScript 通过、18/18 静态页生成**。

> 对齐用的是服务器 `web/`（源码），与 `web_dist/`（产物）同源。这意味着：**仓库源码 ≈ 线上界面**，重新构建不会再得到"另一个陌生的界面"。

## 想改前端怎么办

当前策略仍是**前端冻结、只维护后端**（CI 只同步后端目录）。源码虽已对齐，但改代码 → 重新构建 → 替换产物这条链路**还没有在生产验证过**，所以默认不动。

如果确实要改界面，按下面流程，不要直接覆盖 `web_dist/`：

```bash
# 1) 服务器上装依赖并构建（仓库 web/ 与线上 web_dist 存在历史差异，先本地验证）
cd /opt/chatgpt2api-bk/web
npm ci
npm run build            # next export，输出到 web/out

# 2) 先备份现有产物
cd .. && mv web_dist web_dist.before_$(date +%Y%m%d_%H%M%S)

# 3) 用新构建覆盖，并验证关键页面
cp -r web/out web_dist
systemctl restart chatgpt2api
```

验证清单：登录页、号池列表、设置页保存、图片库翻页。任一项异常就回滚到上一步的备份目录。

> 注意：仓库 `web/` 与线上 `web_dist/` 存在 100+ 文件差异（web/ 更新但从未重新构建部署）。直接用仓库源码构建出来的界面**可能与现在看到的不一样**，所以这一步必须先在非生产环境验证。
