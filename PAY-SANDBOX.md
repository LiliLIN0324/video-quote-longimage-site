# 支付宝沙箱联调：三个值从哪来，怎么填

> 三个凭据只能你本人在开放平台生成/复制，我这边没有你的账号，也拿不到。
> 拿到后不用手改 JSON：跑 `python pay_setup.py setup` 就行，它会校验、写盘、并要求 bridge 热加载。

## 一、三件套的来源（别搞反）

打开 <https://open.alipay.com> → 控制台 → **沙箱**（不是正式应用）：

| 要的东西 | 在哪 | 备注 |
|---|---|---|
| **APPID** | 沙箱应用 → 应用信息 | 形如 `9021000…`，一串数字 |
| **应用私钥** | 沙箱应用 → 开发设置 → 接口加签方式 → 密钥工具生成 | RSA2 / PKCS#8，`BEGIN PRIVATE KEY` 开头；**只存本地** |
| **应用公钥** | 同上，由密钥工具生成 | 复制后**上传**到开放平台，这一串不用填进本项目 |
| **支付宝公钥** | 上传应用公钥后，页面显示「支付宝公钥」 | 这才是要填的第三项，`BEGIN PUBLIC KEY` 开头 |

两个易错点：

- 填的是**支付宝公钥**，不是你自己生成的**应用公钥**。填反了，签名能出、回调验不过。
- 私钥若是 `BEGIN RSA PRIVATE KEY`（PKCS#1），密钥工具里要选 PKCS#8 重新导出；本项目两种都能读，但平台侧要求 PKCS#8。

## 二、填进去（30 秒）

```bat
cd video-quote-longimage
python pay_setup.py setup
```

依次粘贴 APPID、整段私钥（也可以直接给 `.txt` 路径）、整段支付宝公钥，回调地址可空。

非交互写法：

```bat
python pay_setup.py setup --app-id 9021000xxxxxxxxx ^
  --private-key-file app_private_key.txt ^
  --alipay-public-key-file alipay_public_key.txt --yes
```

脚本会：校验 APPID 形态 → 解析私钥并做一次签名自检 → 解析支付宝公钥 → 备份旧配置 → 写 `local.config.json`。**私钥不回显、不进日志。**

`bridge.py` 会检测文件变动自动热加载，不用重启；没在跑就先 `python bridge.py`。

## 三、跑通一单

```bat
python pay_setup.py check     :: 看通道是否已变 sandbox、桥接是否在线
python pay_setup.py smoke     :: 建单 → 终端出码 → 轮询查单
```

- 用**沙箱买家账号**（开放平台 → 沙箱 → 沙箱工具里能看到账号和登录密码）在支付宝 App 里扫码付款。
- 沙箱不扣真钱；终端会从 `pending` 翻到 `paid`，并打印本次流水和剩余次数。
- 中途关掉也没事：`python pay_setup.py smoke --order <订单号>` 接着查。

## 四、回调

本机没有公网地址，支付宝推不到 `/api/pay/notify`，所以本机联调**靠查单补偿**（`/api/pay/order/<id>` 里会翻成 `reconciled`），这已经是完整链路，够验收。

要验证真回调，起一条临时隧道：

```bat
cloudflared tunnel --url http://127.0.0.1:8123
```

把拿到的 `https://xxx.trycloudflare.com/api/pay/notify` 写进 `notifyUrl`（`python pay_setup.py setup` 时可以填），再用 `python pay_setup.py selftest` 复核验签逻辑没被改坏。

## 五、报错对照

| 现象 | 多半是 |
|---|---|
| `ALIPAY_invalid-signature` / 40002 | 私钥和上传的应用公钥不是一对，或填了应用公钥而非支付宝公钥 |
| `ALIPAY_40004` + `isv.invalid-app-id` | APPID 与密钥不匹配，或拿的是正式 APPID 却在沙箱网关 |
| `ALIPAY_20001` / `aop.invalid-auth-token` | 沙箱应用没勾「当面付」能力 |
| 出码成功但一直 `pending` | 扫的是正式支付宝账号，沙箱只认沙箱买家 |
| `insufficient balance` 之类 | 沙箱买家账号余额/状态，换沙箱工具里的账号 |

出码失败时把 `bridge.py` 窗口里那一行原文发我，我按错误码补。

## 六、踩过的坑（都是真遇到的）

1. **待签名字符串必须包含 `sign_type`**。网关回显的串里有 `sign_type=RSA2`，请求签名时只能剔除 `sign`；只有异步通知验签才同时剔除 `sign` 和 `sign_type`。当初两边都剔掉，导致无论换哪把私钥都报 `isv.invalid-signature`。
2. **沙箱二维码只能用沙箱版钱包扫**（`开放平台 → 沙箱 → 沙箱工具`，目前只有安卓版）。用手机上的正式版支付宝扫，必然提示「二维码已失效，请刷新重试」。
3. **周日 12:00 至周一 12:00 沙箱维护**。维护期间 `alipay.trade.precreate` 仍会返回 `qr_code`，但紧接着 `alipay.trade.query` 报 `ACQ.TRADE_NOT_EXIST`——码是假的，扫了就是「已失效」。别在这段时间判断配置对不对。
4. 建单后已内置自查：沙箱通道会在返回二维码前先查一次单，查不到就当场报「沙箱当前不可用」，不再把死码发给页面。
5. **沙箱应用里「系统默认密钥」和「自定义密钥」是两套**。填了自定义密钥没把圆点切过去，网关仍按默认密钥验签；反之亦然。改完必须确认圆点位置和「已启用」状态。

## 七、切正式

`python pay_setup.py setup --live`，前置条件：实名 + 签约「当面付」+ 公网 HTTPS 的 `notifyUrl`。正式环境每笔都是真钱，先用 `--sku export_1`（¥1.90）跑。

## 八、安全线

- 私钥只落在 `local.config.json`（已加进静态服务黑名单，`/local.config.json` 与 `*.db`、`*.py` 一律 404）。
- 不进前端、不进 git、不截图、不发聊天。
- 换密钥后重跑 `setup` 即可，旧文件自动备份成 `local.config.json.bak`——确认新配置能用后记得删掉这个备份。