# 在 Render 上线（含自定义域名 lilicoding.space）

> 目标：`https://lilicoding.space` 打开就是完整站点，页面上的「立即购买」能收真钱。
> 关键点：**Render 上跑的是 `bridge.py`，它同时提供页面和支付接口**，所以这一个服务就够了，不用再单独托管静态站。

## 一、把代码推到 GitHub

Render 只能从 Git 仓库拉代码。项目根目录需要包含：`bridge.py`、`index.html`、`assets/`、`deploy/`、`render.yaml`、`.dockerignore`。

**不要提交** `local.config.json`（里面有私钥和 API Key）、`*.db`、`local.config.json.bak*`——`.dockerignore` 已挡住，不会进镜像。

## 二、在 Render 建服务

1. 打开 <https://dashboard.render.com> → **New +** → **Blueprint**
2. 选你的仓库 → Render 自动读到根目录的 `render.yaml` → **Apply**
3. 它会建一个名为 `vql` 的 Web Service（Docker 运行时，1 GB 磁盘挂在 `/var/data`）

首次部署会因为缺 `VQL_CONFIG_JSON` 起不来，这是预期，下一步补。

## 三、填配置（唯一的密钥入口）

Render → 你的服务 → **Environment** → 新增变量：

- Key：`VQL_CONFIG_JSON`
- Value：下面这段，把三个占位换成真实值

```json
{
  "providers": {
    "siliconflow": {
      "label": "硅基流动 · DeepSeek",
      "base": "https://api.siliconflow.cn/v1",
      "model": "deepseek-ai/DeepSeek-V4.1-Flash",
      "key": "sk-你的硅基流动Key"
    }
  },
  "default": "siliconflow",
  "pay": {
    "currency": "CNY",
    "skus": [
      {"code": "export_1", "title": "单次导出", "times": 1, "amountCents": 190},
      {"code": "export_5", "title": "5 次导出", "times": 5, "amountCents": 790},
      {"code": "export_20", "title": "20 次导出", "times": 20, "amountCents": 2900}
    ]
  },
  "alipay": {
    "appId": "20210071266861",
    "privateKey": "应用私钥整段或一行 base64",
    "publicKey": "支付宝公钥",
    "sandbox": "0",
    "notifyUrl": "https://lilicoding.space/api/pay/notify"
  }
}
```

保存后 Render 会自动重新部署。Render 的环境变量是加密存储的，不会出现在日志里。

> `sandbox: "0"` = 正式环境真扣款；先想用沙箱验证就写 `"1"`，并把网关连着一起换。

## 四、绑自定义域名

1. Render → 服务 → **Settings → Custom Domains → Add Custom Domain** → 填 `lilicoding.space`
2. Render 会给出一个目标，形如 `vql.onrender.com`
3. 去 **Cloudflare（你的 NS 是 kobe/zainab.ns.cloudflare.com）** → DNS → 加一条：

| 类型 | 名称 | 内容 | 代理状态 |
|---|---|---|---|
| CNAME | `@` | `vql.onrender.com` | **仅 DNS（灰云）** |

4. 等 Render 签发证书（通常 1–10 分钟），页面上域名会变成绿色 `Certificate issued`

Cloudflare 用橙云（代理）也能跑，但首次签证书建议先灰云，签发成功后再开橙云并把 SSL 模式设成 **Full (strict)**。

## 五、支付宝侧两处

1. **notifyUrl**：`https://lilicoding.space/api/pay/notify`（已写进上面的配置）
2. **服务器 IP 白名单**：Render 的**出站 IP 不固定**，这是唯一需要额外处理的地方——
   - 先直接上线跑一单：如果正式网关没报 `isv.ip-whitelist-not-match`，说明当面付这条链路不校验 IP，直接可用
   - 如果报了：给服务加 `HTTPS_PROXY` 环境变量指向一个固定出口 IP 的代理（`bridge.py` 用 `urllib`，自动认这个变量），把代理的 IP 填进白名单

## 六、验收（每步都要看到结果）

1. 浏览器打开 `https://lilicoding.space/api/health` → `"mode": "live"`（或 sandbox）
2. 打开 `https://lilicoding.space/#pay` → 三档价格正常、二维码能出来
3. 自己扫码付 ¥1.90 → 页面显示已支付、额度 +1
4. 点「走 API 生成」→ 出图 → 次数变 0
5. 再点一次 → 提示次数不足，不发请求
6. 支付宝商家后台确认这笔 ¥1.90 到账

## 七、Render 上的两个注意点

- **免费实例会休眠**：15 分钟无请求就挂起，下次打开要冷启动 30–60 秒，支付宝回调也可能超时。正式收款请用 **Starter（$7/月）**，磁盘也只在付费实例上提供。
- **重启会丢数据**：只有挂了磁盘（`/var/data`）才持久。`render.yaml` 里已配 1 GB，免费实例忽略这段，订单表会在重启后清空——测试可以，收款不行。