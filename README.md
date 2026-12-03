# 微信未读概览 · wechat-triage

> 把微信里堆积的未读消息按「该先回谁」排好序，并**告诉你为什么**这么排。

一个只看不发的本地小程序：读取微信 PC 端（4.x）的本地数据库，按你**自己定义的规则**
给未读消息打分，给你一份私聊 / 群聊分开的优先级概览。

**不上传、不调云端 API、不需要任何 API Key、不需要大模型。**

![未读概览](docs/screenshots/overview.png)

*左栏「谁在等我」，右栏「群里哪几条值得看」；每条都能展开看分数是怎么算出来的。*

**目录**　[怎么用（三分钟）](#怎么用三分钟) · [界面](#界面) · [工作原理](#工作原理) · [配置](#配置) · [命令行](#命令行) · [已知限制](#已知限制)

---

## 为什么做这个

微信未读多了以后，真正的困难不是「没看到」，而是「不知道该先看哪个」：

- 群聊一屏几百条，几条真正跟你有关的淹没在里面
- 私聊里谁在等你、等了多久，没有地方告诉你
- 「谁比较重要」这件事，**只有你自己知道**，任何模型都只能猜

所以这里做了一个取舍：**重要性不交给模型判断，交给你的规则。**

模型输出的是「事实」（这句话是不是问句、是不是 @你），
你配置的是「价值」（这个人值多少分、多久没回算拖延）。
分数怎么来的，每一条都能展开看到。

---

## 核心特点

| 特点 | 说明 |
|---|---|
| **只读** | 不发送消息、不操控微信窗口、不抢焦点 |
| **纯本地** | 无任何出站网络请求（已实测拦截验证）；唯一「联网」是浏览器访问 `127.0.0.1` |
| **可解释** | 每条消息都给出理由链：`老板 base=95 +57 · 命中「急」+25 · 已逾期 +22` |
| **确定性** | 同样输入永远同样输出，所以改一下权重能立刻重算、立刻看到排序变化 |
| **零训练** | 没有参数需要学习，消息再少也能用 |

---

## 怎么用（三分钟）

> **macOS 用户先看这里。** 下面这套三分钟流程是 Windows 的：Windows 版会自己从
> 微信进程里取密钥读库，**不需要额外步骤**。macOS 上微信库是加密的，照 Windows
> 步骤走会在「重新采集」时报「数据库还是加密状态」。
> macOS 只需要多两条命令（连别的仓库都不用看）：
> pip install wxq → python -m wechat_triage prepare，
> 然后照常启动即可。详见 [macOS 怎么用](#macos-怎么用)。

### 0. 准备

| 需要 | 说明 |
|---|---|
| Windows 10 / 11 | 依赖微信 PC 端的进程与数据库布局 |
| 微信 PC 版 4.x | **保持登录状态**（程序要从进程内存里取数据库密钥） |
| Python 3.10+ | [下载](https://www.python.org/downloads/)，安装时勾选 **Add python.exe to PATH** |
| macOS（可选） | 可用，但**必须先解密**，见 [macOS 怎么用](#macos-怎么用) |

### 1. 下载

```bat
git clone https://github.com/Lzh289/wechat-triage-.git
cd wechat-triage-
```

没装 git 也可以：在仓库页面点 **Code → Download ZIP**，解压后进入该目录。

### 2. 安装依赖

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

只会装一个包 `wechatauto-replica`，它负责读微信的本地数据库。

（可选）想直接沿用微信里的联系人标签：

```bat
.venv\Scripts\python.exe -m wechat_triage import-tags
```

### 3. 启动

```bat
start.bat
```

等价于 `.venv\Scripts\python.exe -m wechat_triage panel`。

会同时启动两样东西：**桌面火花挂件**（悬浮在右上角，未读越多填得越满）和**面板窗口**（Edge / Chrome 的 app 模式）。**关掉面板窗口程序就退出了**，挂件也会一起关。
首次启动会在后台自动采集，大约 1 分钟，页面显示「采集中…」并自动刷新。

### 4. 第一次打开：先定「谁更重要」

首次进入的是**设置页**，不是概览页——因为这个程序的核心规则由你决定，
不设置就只能给你一个黑盒排序。填完点「完成设置」进入概览，之后点右上角「设置」随时改。

### 5. 每天怎么用

1. 双击 `start.bat`
2. 看左栏「私聊 · 谁在等我」——那是你欠的回复
3. 卡片点「看理由」，能看到这一分是怎么算出来的
4. 不方便现在回的，点「本机忽略」；有新消息时会重新出现

> 程序**只读**：不替你回复、不标记已读、不向任何服务器发送内容。

### 没有微信也想先看效果？

```bat
.venv\Scripts\python.exe examples\make_demo_db.py demo.db
.venv\Scripts\python.exe -m wechat_triage serve --db demo.db --no-collect
```

会用假数据生成一个演示库，界面完全一样（不含真实聊天内容）。

---

## 界面

启动时会有一段约 2 秒的开场动画——只有一行 *For better communication*，字母从左到右逐个浮现，然后整体淡出：

![开场动画](docs/screenshots/intro.png)

**第一次打开会先让你设置权重**——重要性是这个程序的核心规则，不设置就只能给你一个黑盒排序。

![首次设置](docs/screenshots/setup.png)

左边填，右边是**用你自己真实的未读消息**实时算出来的效果；改一个基础分，右边排序立刻变。

主界面的几条设计取舍：

- **私聊**回答「我欠了谁的回复」，**群聊**回答「哪几条值得打扰我」——两个不同的问题，所以分两栏
- 每条都能「看理由」，展开完整分数构成，包括被关键词封顶截断的部分
- 顶栏的「另有 N 条未显示」是诚实统计：公众号、读不到正文、你本机忽略的都会算进去，
  免得你怀疑「微信明明有几百条，怎么只显示这几条」
- 「本机忽略」只影响这个面板，微信里仍然算未读；那个会话来了新消息会自动回来

---

## 桌面火花挂件

不想开网页也能知道「有没有该回的消息」——桌面上放一朵小火花：

![桌面挂件](docs/screenshots/widget.png)

| 状态 | 表现 |
|---|---|
| 没有未读 | 只有灰色轮廓，**中间是透明的**，能看见后面的桌面 |
| 有未读 | 从底部往上填，**越满越亮**：少量未读是暗橙色的小火苗，接近满时逐渐白热 |
| 填满 | 轮廓开始抖动、火星上升、颜色呼吸——一眼就知道「该回消息了」 |

> **想要更好看？** 默认用 Tkinter 渲染（纯标准库，零依赖），只有纯色分层。
> 装上 PyQt6 后会自动改用 QPainter 渲染，做出**多层渐变火焰 + 柔光晕 + 火星**：
>
> ```bat
> pip install PyQt6
> ```
>
> 没装也不影响使用，只是效果朴素一些。想强制指定渲染器用 `--renderer qt|tk`。

### 换成自己的火花

内置的火焰素材在 `wechat_triage/assets/spark.png`（1024×1024，透明背景）。
**换风格不用改代码**——做一张透明背景的 PNG 覆盖它就行：

- 必须是带 alpha 通道的 PNG；白底图会被拒绝，自动退回内置矢量火焰
- 建议 512~1024 见方，火焰居中
- 「没有未读」时显示的那圈轮廓，也是从这张图的 alpha 自动提取的，
  换图后轮廓会跟着变

也可以临时指定别的图：

```bat
python -m wechat_triage widget --asset D:\art\my-flame.png
```



```bat
REM 默认 50 条填满，每 60 秒刷新
python -m wechat_triage widget
REM 20 条就烧起来
python -m wechat_triage widget --capacity 20
REM 大一点
python -m wechat_triage widget --size 220
```

- **单击**：回到面板窗口（已开着就切回去，不会新开页面；没开着会自动启动）
- 拖动可以移动位置，**下次打开还在原处**
- 右键菜单：打开面板 / 立即刷新 / 显示未读数 / 退出
- 双击：显示或隐藏未读数字
- 采集在后台线程，窗口不会卡；和面板同时开也不冲突
- 纯标准库 Tkinter，没有新增依赖

---

## 工作原理

### 「未读」是怎么定义的

微信本地库**没有逐条已读标记**，但有两处信息可以组合：

1. `SessionTable.unread_count` —— 每个会话的未读数（微信红点上的数字）
2. `SessionUnreadListTable_*` —— **微信自己维护的未读消息清单**，逐条记录了 local_id

实现上优先用第 2 个的精确清单，按 local_id 唯一匹配，不会把已读消息错当成未读。

但实测发现这份清单**并不总是完整**：微信说「遇金易」有 1 条未读，清单里一条没有；
说「12355青年之声」有 10 条，清单只有 3 条。所以规则是：

> 清单能覆盖全部未读数时采信清单；覆盖不了就退回「取最后 N 条」的推断。

宁可回到近似，也**不让面板上的条数和微信对不上**。

> ⚠️ 更早的版本用「程序没处理过的消息」当未读，结果把历史回填全算成未读，
> 显示 5000 多条——**这是错的**。「未回」不等于「未读」。

### 打分构成

```
total = 身份分 × 0.6 + 内容分 + 上下文分 + 紧迫分 − 陈年降级   （再 clamp 到 0-100）

身份分   标签基准分（老板 95 / 家人 85 / 同事 55 …）
内容分   关键词提升与过滤（累加，但有上限，防止营销号堆词冲榜）
上下文分 是否 @我、是否问句、私聊加成、连续未回、是否已回过
紧迫分   按「回复时限」的进度递增，逾期后加速上升
陈年降级 超过 N 天没人看的消息按天扣分（默认 3 天起，每次 8 分，封顶 32）
```

**非文本消息也算数**（读不到正文，但类型本身说明「有人要你知道点什么」）：

| 类型 | 加分 |
|---|---|
| 文件 / 链接 / 卡片 | +15 |
| 位置 | +10 |
| 图片 | +8（截图/照片值得看，但低于文件） |
| 视频 / 语音 | +5 |
| 未知类型（升级后新增的） | +3 |
| 动画表情 | −10（计数，但不打扰） |

**文本按字数给不同的分**（配置项 `text_length.bands`，可自行调整）：

| 字数 | 加分 |
|---|---|
| ≤ 4（「好」「嗯」「收到」） | −3 |
| 5–15 | 0 |
| 16–40 | +4 |
| 41–100 | +7 |
| > 100 | +10 |

> 关键词只匹配真正读到正文的文本。图片/文件/表情显示的是类型标签，
> 不参与关键词匹配（否则「[动画表情]」会被过滤词误伤）。

最后按阈值切成 **P0 立刻回 / P1 今天回 / P2 有空看 / P3 可忽略**。

### 几条经过实测修正的规则

这些都是拿真实数据跑出来的，写在代码注释里也写在这里：

1. **关键词必须封顶**。`急 + 马上 + 今天 + 截止` 累加能到 135 分，
   一条营销消息就冲到第一名。现在有 `max_boost`（默认 40）。

2. **「已回过」用乘数而不是减分**。减 25 分会被关键词累加淹没，改成 `× 0.5`。

3. **群消息没被点名时最高只排到 P2**。否则热闹的群里「关键词 + 连续未回」的加成
   会把所有私聊压下去——实测第一版 14 个 P0 全是群。

4. **只认「@ + 自己的昵称」，不认 `@` 开头**。群里大量 `@所有人`、`@别人` 的消息，
   早期把 `@` 开头都算成 @我，误判率 96%（273 条里只有 10 条是真的）。

5. **公众号默认排除**。服务号（`gh_*`）和微信内部会话的未读会正常累加，
   但消息库里读不到正文，而且它们也不是「谁在等我」。
   实测 747 条未读里有 712 条来自它们。排除掉的部分会在顶栏显示「另有 N 条未显示」。

6. **免打扰不参与打分**。它只决定「要不要提醒你」，不决定「谁更该先回」。
   否则半夜打开面板，所有消息都被压平，反而看不出谁在等你。

7. **陈年未读自动降级**。4 天没看的消息如果还按「紧迫分拉满」排在最前面，
   等于在提醒你去处理一件早就凉了的事。超过 3 天开始按天扣分。

8. **未读清单不能无条件采信**。见上文「未读是怎么定义的」——清单会缺条目，
   缺了就必须退回推断，保证条数和微信一致。

---

## 微信联系人标签（自动映射）

微信「通讯录 → 标签」里已有的分组可以直接复用，不用一个个手动分配。

```bat
.venv\Scripts\python.exe -m wechat_triage import-tags --dry-run   :: 先看会做什么
.venv\Scripts\python.exe -m wechat_triage import-tags             :: 真的写入配置
```

它会：

1. 读取你微信里的**联系人标签**（如「初中同学」「舅舅」「网友」）
2. 为每个标签在本程序里建一个同名标签（默认 `base=50 / 240 分钟`，需要你按关系远近调）
3. 把带标签的会话分配过去

> 标签存在哪？`contact.db` 的 `contact_label` 表存定义，
> 联系人对应哪些标签存在 `contact.extra_buffer` 这个 protobuf 的**字段 30**，
> 值是逗号分隔的 id 字符串。多标签也支持，例如「舅舅」→ `"1,4"` → 舅舅 + 非同学。
> 这条逆向结论是靠一个真实样本（备注「张三」→ `"11"` → 初中同学）定位的。

如果一个联系人被打了多个标签，**按你在微信里排的第一个标签归类**——
所以「舅舅 + 非同学」这种组合不会掉进泛标签里。

想把几个微信标签折叠成同一个本程序标签，加一段映射：

```jsonc
"tag_mapping": { "初中同学": "同学", "高中同学": "同学", "大学同学": "同学" }
```

设置页的「③ 给会话分配标签」会把每个会话的**微信标签**和**本程序标签**并列显示，
方便你对照着改。

---

## 平台支持

| 平台 / 客户端 | 状态 | 说明 |
|---|---|---|
| **Windows · 微信 PC** | ✅ 完整 | 直接读本地库，密钥自动提取 |
| **macOS · 微信** | 🟡 可用（需先解密） | 打分/存储/面板完全复用，解密交给现成工具 |
| **Windows · 企业微信** | 🟡 可用（需先解密） | 同上；加密方案不同，是 wxSQLite3 AES-128 |

用 `--source` 指定数据源（默认按操作系统自动判断）：

```bat
REM 个人微信（默认）
python -m wechat_triage sessions

REM 企业微信
python -m wechat_triage sessions --source wecom
```

### 企业微信怎么用

企业微信和微信**不是同一套加密**：

| | 个人微信 4.x | 企业微信 5.x |
|---|---|---|
| 加密算法 | SQLCipher 4（每库独立 key + PBKDF2） | **wxSQLite3 AES-128-CBC**（每库 16 字节 key，无 HMAC） |
| 消息正文 | 明文或 zstd 压缩 | **protobuf 包装**（`content → f1 → f2 → f1` 才是文本） |

解密同样交给现成工具（[wechat-decrypt](https://atomgit.com/gcw_xlkU87N4/wechat-decrypt)）：

```bat
REM 需要企业微信保持登录运行
pip install pycryptodome
python find_wxwork_keys.py
python decrypt_wxwork_db.py

REM 用解密出来的目录跑本程序
python -m wechat_triage digest --source wecom --db-dir <解密后的目录>
```

已在真实企业微信数据上验证：密钥提取、解密、消息解析全链路可用。

> ⚠️ **读到的是快照，不是实时数据。** 解密出来的是某一时刻的副本，之后收到的新消息
> 在重新解密之前不会出现。程序会对比原库的文件时间，落后就打印提醒：
> `解密数据比企业微信原库落后约 N 分钟`。
> 想随时更新，重跑一次 `decrypt_wxwork_db.py` 即可（密钥已缓存，几秒完成）。

> 解密工具原仓库曾被 DMCA 下架，上面给的是 AtomGit 镜像。

### macOS 怎么用

微信 Mac 和 Windows 用的是同一套 WCDB（SQLCipher 4）加密方案，库结构也一致，
所以本项目除了「取密钥 + 解密」这一步，其余代码是跨平台的——CI 里 3 个 Ubuntu
任务全绿就是证据。

用法三步，前两步只做一次，全程不需要去读别的仓库：

**1. 装一次解密依赖**

```bash
python -m pip install wxq
```

**2. 让本程序自己解密**

```bash
python -m wechat_triage prepare
```

它会自动找到微信数据目录、从微信进程取密钥、把所有库（含 `-wal`）解密到
`~/.wechat_triage/decrypted/`。macOS 的额外门槛是 SIP 会拒绝 `task_for_pid`，
需要先给微信重新签名才能读进程内存——`wxq` 会尝试自动处理；
失败时会提示「允许终端完全磁盘访问 / 用 sudo 重试」。

**3. 启动**

```bash
python -m wechat_triage panel
```

之后**不需要再传 `--db-dir`**：程序会优先使用 `prepare` 解好的目录。
想强制重新取密钥（换账号、微信升级后）加 `--force`：

```bash
python -m wechat_triage prepare --force
```

### 已经有别人解密好的目录？

直接指过去就行，目录结构和微信原版一致
（`<账号>/db_storage/{session,message}/...`），指到上一层或账号目录本身都认：

```bash
python -m wechat_triage sessions --db-dir ~/解密输出目录
python -m wechat_triage panel    --db-dir ~/解密输出目录
```

### 不想用 wxq？

也可以自己用别的工具（[wechat-mac-export](https://github.com/rmqg/wechat-mac-export) 等）
解密出明文 `db_storage`，再用 `--db-dir` 指过去。本程序只读，不关心是哪个工具解出来的。

### 为什么不在本项目里自己实现解密

手写 SQLCipher 页解密，一旦在**保留区长度**或**页首布局**上差一个字节，
产出的不是报错，而是**结构正确但内容是乱码的数据库**——这比报错糟得多。
这类活交给经过真机验证的实现更负责任。

所以本项目的做法是：解密交给成熟工具，自己只负责「读解密后的库 → 打分 → 展示」。
如果目录里还是密文，会明确提示「需要先解密」，而不是抛出
`file is not a database` 这种看不懂的错误。

---

## 配置

两种方式，改完即时生效：

- **网页面板** → 右上角「设置」（推荐）
- **直接编辑** `triage.json`

主要字段：

```jsonc
{
  "labels": {                    // 标签：基础分 + 回复时限
    "老板": { "base": 95, "sla_minutes": 15,  "notify": "always" },
    "家人": { "base": 85, "sla_minutes": 60,  "notify": "always" },
    "同事": { "base": 55, "sla_minutes": 480, "notify": "silent" },
    "广告群": { "base": 90, "sla_minutes": 60, "muted": true }
  },
  "assignments": { "王总": "老板", "老妈": "家人" },   // 谁来用哪个标签（wxid 或显示名）
  "tag_mapping": { "初中同学": "同学" },              // 微信标签 -> 本程序标签（可选）
  "sensitivity": "balanced",                          // strict / balanced / loose
  "keywords": {
    "boost":    [{ "w": "急", "d": 25 }, { "w": "合同", "d": 20 }],
    "suppress": [{ "w": "收到", "d": -20 }, { "w": "哈哈", "d": -15 }],
    "max_boost": 40
  },
  "quiet_hours": { "enabled": true, "from": "22:30", "to": "08:00",
                   "except_labels": ["家人"] },
  "staleness": { "enabled": true, "days": 3, "penalty_per_day": 8, "max_penalty": 32 },
  "group_defaults": { "base": 25, "mention_me": 40, "cap_without_mention": true }
}
```

`config.example.json` 是完整的默认值，可以对照。

---

## 命令行

```
python -m wechat_triage panel         一键启动（等同 start.bat）
python -m wechat_triage serve         启动网页面板（不带应用窗口）
python -m wechat_triage digest        采集 + 打印文本概览
python -m wechat_triage sessions      列出微信会话（用于填白名单）
python -m wechat_triage collect       只采集不打分
python -m wechat_triage init          生成默认配置
python -m wechat_triage import-tags   导入微信联系人标签（加 --dry-run 只预演）
python -m wechat_triage widget        桌面火花挂件（未读越多填得越满）
```

---

## 语音消息转文字（可选）

语音消息默认只显示「[语音]」。装上两个可选依赖后，可以把语音转成文字，
和普通消息一样参与打分和预览——**全程本地，音频不会离开你的电脑**。

```bat
.venv\Scripts\python.exe -m pip install pilk faster-whisper
```

然后补转历史语音（只处理有未读的会话，结果会缓存）：

```bat
.venv\Scripts\python.exe -m wechat_triage transcribe
```

想每次采集都顺带转新语音，加 `--transcribe`，或者在 `triage.json` 里常开：

```json
"voice": {"enabled": true, "model": "small", "max_per_session": 5}
```

- 模型可选 `tiny` / `base` / `small` / `medium`：越大越准，也越慢
- 默认 `small`，CPU 上一条 2~5 秒的语音约 2~4 秒
- 首次使用会自动下载模型（约 460MB）；国内网络默认走 hf-mirror 镜像，
  也可以自己设 `HF_ENDPOINT`
- 识别结果按「会话 + 消息 id」缓存，同一条语音只转一次

> 识别是本地模型，口语、方言、嘈杂环境下会有错字，适合快速判断「要不要回」，
> 不适合当作逐字准确的转写。

## 数据采集失败？先跑体检

面板弹「采集失败」时不用猜，跑一次体检，它会逐项告诉你缺什么、下一步怎么修：

`at
.venv\Scripts\python.exe -m wechat_triage doctor
`

它会检查：配置文件、数据源（明文还是加密）、本地缓存新旧，并在最后给出可以照抄的命令。

### macOS 上前提：必须先解密

macOS 上微信的数据库是加密的（SQLCipher），本程序**只读、不解密**。
如果体检显示「密文」，说明你指到了微信的原始数据目录（db_storage），需要先导出明文：

1. 用现成工具取密钥并解密（wxq、wechat-mac-export 等；macOS 读密钥通常需要
   重新签名微信或调整 SIP，按工具文档来）
2. 解密出明文目录后，指向它重新启动：

`ash
python -m wechat_triage panel --db-dir ~/somewhere/decrypted/db_storage
`

3. 再跑一次体检确认：

`ash
python -m wechat_triage doctor --db-dir ~/somewhere/decrypted/db_storage
`

面板里遇到同样的错误会直接弹出引导页，步骤与上面一致。

## 已知限制

| 限制 | 说明 |
|---|---|
| **微信升级可能失效** | 读取本地库需要从微信进程内存提取解密密钥，偏移量随版本变化。失效时请升级 `wechatauto-replica` |
| **语音 / 图片读不到正文** | 保留消息位置用于判定未读，暂不参与文本概览，计入「未显示的未读」 |
| **公众号读不到消息** | 所以默认排除，不影响真人会话 |
| **@ 检测是文本启发式** | 真正的 @ 信息在 protobuf 里，暂未解析；靠「@+自己昵称」匹配，可能漏判 |
| **未读清单可能缺条目** | 缺条目时按最后 N 条对方消息推断；采集上限、无正文消息和过滤会使显示数少于源未读数，差额单独展示 |
| **已读状态跟随微信** | 手机上读过的，PC 端的 `unread_count` 可能不同步 |
| **平台读取方式不同** | Windows 微信使用 `wechatauto-replica`；macOS 微信和企业微信读取事先解密的快照 |

---

## 目录结构

```
wechat_triage/
├── config.py      默认配置、深合并、校验、原子读写
├── source.py      只读数据源（Windows，直接读本地库；含按平台选择的工厂）
├── mac_source.py  macOS 数据源（读解密后的库，查询逻辑与 Windows 一致）
├── collector.py   增量采集、归一化、范围过滤
├── store.py       SQLite：会话、消息、本机忽略状态
├── scorer.py      打分引擎（纯函数，可解释，零网络）
├── pipeline.py    存储 → 打分 → 会话排序
├── digest.py      文本概览渲染
├── server.py      内置 HTTP（只用标准库，只绑 127.0.0.1）
├── panel.py       一键启动器（起服务 + 开应用窗口 + 关窗即退出）
└── web/           前端（原生 HTML/CSS/JS，无构建步骤）
tests/             Python 回归测试与无依赖的 Node.js 前端测试
examples/          离线演示与演示库生成
```

---

## 开发

```bat
:: 跑测试（不需要微信）
.venv\Scripts\python.exe -m unittest discover -s tests -v

:: 前端回归（需要 Node.js 22）
node --test tests/test_web.cjs

:: 生成演示数据看效果
.venv\Scripts\python.exe examples\make_demo_db.py demo.db
.venv\Scripts\python.exe examples\demo_pipeline.py
```

`scorer.py` 与 `pipeline.py` 都是纯函数，测试不需要真实微信；采集层用鸭子类型的
`FakeSource` 替身，同样不依赖微信。

升级后先安装 `requirements.txt`（新增 `zstandard`），重新启动面板并完成一次采集。
缓存会自动迁移并补齐非文本位置；配置下次保存时升级到 v2，保留删除标签的结果。
直接调用 HTTP 写接口时，先从同源 `/api/token` 读取令牌，再以
`X-Triage-Token` 请求头和 `application/json` 提交。`/api/config` 与 `/api/preview`
默认合并局部配置；完整表单使用 `{"config": {...}, "replace": true}`。

---

## 免责声明

- 本项目**只读取**你自己登录账号在本机的微信数据，**不发送任何消息**。
- 读取微信本地数据库、从进程内存提取密钥属于逆向工程手段，**可能违反微信用户协议**，
  存在账号风险。请自行评估，仅用于个人、本机、自用。
- 本项目不提供任何绕过微信安全机制的功能，不用于爬取他人数据。
- 使用本软件产生的任何后果由使用者自行承担。

## 许可证

[MIT](LICENSE)
