# 部署到公网（正式收款用）

正式收款的前提是三件事同时成立，缺一件都收不了钱：

1. **正式应用**已实名、已签约「当面付」，且三件套是**正式应用**的（不是沙箱那套）
2. 后端跑在**公网可访问**的服务器上，域名 + HTTPS（支付宝回调只认 https、默认 443）
3. 开放平台里配了**服务器出口 IP 白名单**（资金类接口，不配会拦全部请求）

本地那套 `127.0.0.1:8123` 只能自己扫着玩，外部用户访问不到。

## 一、服务器上准备

```bash
sudo useradd -m -r -s /usr/sbin/nologin vql
sudo mkdir -p /opt/vql /var/lib/vql
sudo chown -R vql:vql /opt/vql /var/lib/vql
```

把整个项目目录同步到 `/opt/vql`（**不要**带 `pay.local.db`、`.box-agent-scratch`、`local.config.json.bak*`）。

```bash
cd /opt/vql
python3 -m venv .venv
.venv/bin/pip install -r deploy/requirements.txt
sudo -u vql chmod 600 local.config.json
```

`local.config.json` 里放正式凭据（在本地先跑 `python pay_setup.py setup --live` 生成，或直接在服务器上跑一次），权限 600，属主 vql。

## 二、托管方式（二选一）

### A. systemd + Caddy（推荐，轻）

```bash
sudo cp deploy/vql-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vql-bridge
curl -s http://127.0.0.1:8123/api/health
```

Caddy 反代（自动签 HTTPS 证书）：

```bash
sudo apt install -y caddy
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
sudo sed -i 's/{\$VQL_DOMAIN}/你的域名/' /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

### B. Docker Compose

```bash
export VQL_DOMAIN=你的域名
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f bridge
```

`Caddyfile` 里用的是容器名 `bridge`，只对 compose 有效；systemd 那条路请把 `bridge:8123` 改成 `127.0.0.1:8123`。

## 三、切正式通道

```bash
python pay_setup.py setup --live     # 填正式 APPID / 应用私钥 / 支付宝公钥 / 回调地址
python pay_setup.py check            # 模式应为 live，网关为 openapi.alipay.com
python pay_setup.py ping             # 签名是否被正式网关接受
```

`notifyUrl` 填 `https://你的域名/api/pay/notify`。不填也能收款，但只能靠页面轮询查单补偿，掉单时对账会麻烦。

## 四、首单验收（用真钱，¥1.90）

```bash
python pay_setup.py smoke --sku export_1 --timeout 180
```

终端出码 → 用**你自己的正式支付宝**扫 → 付 ¥1.90。看到：

- `status=paid`、`paidAt` 有值
- `entitlement` 从 0 变 1
- 页面点「走 API 生成」→ 成功 → 次数变 0，流水多一条

然后到支付宝商家后台核对这笔 ¥1.90 是否入账。**对不上就以支付宝后台为准**，别信本地状态。

## 五、上线后必须盯的

| 项 | 说明 |
|---|---|
| 回调 | `notifyUrl` 要能返回纯文本 `success`，否则支付宝会重投 8 次 |
| 证书 | Caddy 自动续期；用 nginx 的话配 certbot |
| 备份 | `pay.local.db` 每天备份，里面是订单与扣次流水 |
| 日志 | `bridge.py` 输出不含密钥；Caddy 访问日志保留 5 份 |
| 端口 | 只开 80/443，8123 不对公网开放 |

## 六、当前实现边界（上线前要知情）

- **没有退款接口**：用户要退只能去支付宝商家后台手工退，本地订单状态不会自动回写。
- **没有对账单下载**：日终对账目前靠商家后台 + 本地 `orders` 表人工比。
- **扣次是“先查后扣”**：生成成功后扣，若用户在生成中途断网，可能出现“生成了但没扣”，属已知窗口。
- 单实例 SQLite：够日均几千单，量再大要换 Postgres。
