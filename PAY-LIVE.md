# 正式收款接入清单（支付宝侧）

> 目标：页面上的「立即购买」能收**真钱**，订单付完自动到账、生成时扣次。
> 服务器部署见 `deploy/README.md`；沙箱联调见 `PAY-SANDBOX.md`。

## 一、正式应用的前置条件

| 条件 | 在哪看 | 不满足会怎样 |
|---|---|---|
| 企业/个体户实名认证通过 | 开放平台 → 账号中心 | 无法签约产品 |
| 应用状态「已上线」 | 控制台 → 应用详情 | 正式网关拒绝调用 |
| 已签约**当面付**（`FACE_TO_FACE_PAYMENT`） | 产品中心 → 当面付 → 签约 | `aop.no-product-reg-by-partner` |
| 接口加签方式 = 公钥模式（或证书模式） | 应用 → 开发设置 → 接口加签方式 | `isv.invalid-signature` |
| **服务器 IP 白名单**已配置 | 应用 → 开发设置 → 服务器 IP 白名单 | 正式环境**拦截全部请求** |

IP 白名单填的是**服务器的公网出口 IP**，不是本机 IP：

```bash
curl -s https://api.ipify.org        # 在服务器上跑，出来的就是
```

换机器、换机房、加负载均衡都要回来补。沙箱不校验这项，所以本地永远试不出来。

## 二、三件套（正式的那套，别用沙箱的）

在**正式应用**（如 `20210071266861`）里取：

1. **APPID** — 应用详情页顶部
2. **应用私钥** — 你自己生成的私钥；`python pay_setup.py pubkey` 能导出与之配对的**应用公钥**
3. **支付宝公钥** — 上传应用公钥并保存后，页面生成的那一串（不是你自己生成的公钥）

私钥格式 PKCS#8（`BEGIN PRIVATE KEY`）最稳；PKCS#1 也能用，脚本会归一化。

## 三、写入配置并切通道

```bash
python pay_setup.py setup --live
python pay_setup.py check     # 模式 live，网关 openapi.alipay.com
python pay_setup.py ping      # 正式网关认不认你的签名
```

`check` 里 `回调` 一行应显示 `https://你的域名/api/pay/notify`。回调必须：

- HTTPS、默认 443（不能带端口）
- 公网可达，返回**纯文本 `success`**（不是 JSON）
- 验签失败返回 `failure`，支付宝按 4m/10m/10m/1h/2h/6h/15h 重投

本地已有的 `/api/pay/notify` 会验签、改单、幂等重投，只要求 `notifyUrl` 填对。

## 四、验收顺序（每步都要看到证据）

1. `ping` 通过 → 签名与密钥对没错
2. 建一单 ¥1.90 → 出码，且 `alipay.trade.query` 能查到这笔交易
3. 自己扫码付款 → 本地 `status=paid`，`entitlement` +1
4. 商家后台确认这笔钱真的到账（**以支付宝后台为准**）
5. 页面点「走 API 生成」→ 成功 → 扣 1 次，流水 +1
6. 再点一次 → 402「次数不足」，不发请求、不扣次

## 五、上线风控（建议先做，再放量）

- 单笔金额只认服务端 `local.config.json` 的 SKU，前端传什么都会被忽略（已实现）
- `/api/pay/create` 加限流：同一 owner 60 秒内最多建 3 单（防刷码）
- 本地订单保留 90 天，`consumptions` 永久保留（对账依据）
- 密钥文件权限 600，属主为运行用户；不进 git、不进镜像层

## 六、错误码对照

| 报错 | 原因 | 处理 |
|---|---|---|
| `isv.invalid-signature` | 私钥与登记的应用公钥不配对；或待签串少了 `sign_type` | `pay_setup.py pubkey` 导出公钥重新上传；确认签名实现包含 `sign_type` |
| `isv.ip-whitelist-not-match` | 服务器 IP 不在白名单 | 加白名单，或在错误文案里核对实际 IP |
| `aop.no-product-reg-by-partner` | 没签「当面付」 | 产品中心签约 |
| `isv.insufficient-isv-permissions` | 应用未上线 / 权限不足 | 提交上线审核 |
| `ACQ.TRADE_NOT_EXIST` | 交易没落地（维护窗口或建单失败） | 查沙箱/正式公告；本地已内置死码拦截 |
| `isv.missing-signature-config` | 应用没配对应签名算法的公钥 | 接口加签方式里补公钥并保存 |

## 七、还没做的（上线前知情）

- **退款**：无接口，去商家后台手工退，本地状态不会自动回写
- **对账单**：无自动下载，靠后台 + 本地 `orders` 人工核对
- **多实例**：SQLite 单文件，多副本要换 Postgres 并改造 `db_connect`