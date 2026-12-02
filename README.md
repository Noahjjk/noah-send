# Noah Quick Transfer

跨设备「文字 + 文件」快速传输网页。无需登录、无需验证，打开网页即可把文字或文件送到另一台设备。

线上地址：https://send.jiankuo.top/

## 功能

- 文字传输：粘贴文字 / 链接 / 代码，一键发送，另一台设备刷新即可复制。
- 文件传输：拖拽或点击上传，多文件并发上传，实时显示进度与速率；已上传文件可下载、可复制分享链接。
- 无登录：前后端都不需要账号。
- 自动清理：文件默认保留 7 天，过期自动删除。
- 单文件上限 2GB、总容量上限 12GB（可用环境变量调整）。
- 浅色 UI，双标签（文字 / 文件），响应式，支持移动端。

## 架构

```
浏览器
  │  HTTPS (HTTP/2)
  ▼
nginx  ── 静态页面 / API 反向代理 / 文件内部直出 (X-Accel-Redirect + sendfile)
  │
  ▼
FastAPI (uvicorn, 127.0.0.1:8003)
  ├── 文字接口：代理到 jiankuo.top 的 /api/clipboard/public-*
  └── 文件接口：本地落盘 + SQLite 元数据
```

## 传输速率优化

- 上传：nginx `proxy_request_buffering off` + FastAPI `request.stream()` 边收边写盘，不做整包缓冲。
- 下载：应用只返回 `X-Accel-Redirect`，由 nginx `sendfile` 零拷贝直出，支持 `Range` 断点续传。
- nginx：HTTP/2、upstream keepalive、关闭代理缓冲、大文件超时。
- 系统：启用 BBR 拥塞控制并调优 TCP 缓冲区（见部署第 5 步）。

> 注意：实际公网速度还受服务器出网带宽限制。本项目已把服务端路径做到无额外开销；若服务器带宽只有几 Mbps，需升级带宽或前置 CDN 才能进一步提速。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` `/send` | 传输页面 |
| POST | `/api/files/upload?name=&mime=` | 原始字节流上传（请求体即文件） |
| GET | `/api/files/list` | 文件列表 |
| GET | `/api/files/{id}` | 下载（`?inline=1` 可内联预览） |
| GET | `/healthz` | 健康检查 |
| POST | `/api/clipboard/public-send` | 文字发送（代理） |
| GET | `/api/clipboard/public-list` | 文字列表（代理） |

文件元数据保存在 `storage/files.db`（SQLite），文件实体在 `storage/files/` 下，文件名随机且不可猜测。

## 部署

1. 安装依赖：

```bash
cd /root/send_service
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

2. 准备存储目录（需要 nginx 用户可读）：

```bash
mkdir -p /www/send_storage/files
chmod 755 /www/send_storage /www/send_storage/files
```

3. 安装 systemd 服务：

```bash
cp deploy/send.service /etc/systemd/system/send.service
systemctl daemon-reload
systemctl enable --now send
```

4. 配置 nginx：参考 `deploy/nginx.conf`，把站点域名、证书路径换成自己的；关键是 `/api/files/upload` 的流式配置和 `/_files/` 的内部直出。

5. 建议的系统调优（可选）：

```bash
cat > /etc/sysctl.d/99-noah-net-tune.conf <<'EOF'
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.ipv4.tcp_rmem = 4096 87380 16777216
net.ipv4.tcp_wmem = 4096 65536 16777216
net.ipv4.tcp_slow_start_after_idle = 0
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_fastopen = 3
net.ipv4.tcp_notsent_lowat = 131072
EOF
modprobe tcp_bbr
echo tcp_bbr > /etc/modules-load.d/bbr.conf
sysctl --system
```

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SEND_STORAGE` | `/www/send_storage` | 存储根目录（内含 files/ 与 files.db） |
| `MAX_FILE_SIZE` | `2147483648` | 单文件上限（字节，默认 2GB） |
| `MAX_TOTAL_SIZE` | `12884901888` | 总容量上限（字节，默认 12GB） |
| `FILE_TTL` | `604800` | 文件保留秒数（默认 7 天） |

## 安全提示

- 文件名为随机 ID，链接不可猜测；但任何拿到链接的人都能下载，请勿传输敏感隐私内容。
- 若需要访问控制，可在 nginx 增加 basic auth 或把上传/下载接口放到内网。
