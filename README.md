<div align="center">

```
██╗  ██╗   ██████╗  █████╗  ██████╗  █████╗
██║ ██╔╝ ██╔════╝ ██╔══██╗ ██╔══██╗██╔══██╗
█████╔╝  ██║      ███████║ ██║  ██║███████║
██╔═██╗  ██║      ██╔══██║ ██║  ██║██╔══██║
██║  ██╗ ╚██████╗ ██║  ██║ ██████╔╝██║  ██║
╚═╝  ╚═╝  ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚═╝  ╚═╝
```

# 🧬 DNAGA

### *Make OKDNA Great Again* 🇺🇸➡️🧬

**一个为我自己写的《二重螺旋》挂机助手，顺手开源。**

精简 · 专注 · 无限循环 —— 只留下每天真正在用的那几个任务，
把 UI 里用不上的东西全部砍掉，砍到只剩核心。

[![平台](https://img.shields.io/badge/Windows_10_11-0078D6?style=for-the-badge&logo=windows&logoColor=white)](#-运行环境)
[![Python](https://img.shields.io/badge/Python_3.12-3776AB?style=for-the-badge&logo=python&logoColor=white)](#-运行环境)
[![协议](https://img.shields.io/badge/AGPL--3.0-8A2BE2?style=for-the-badge&logo=gnu&logoColor=white)](LICENSE)
[![构建](https://img.shields.io/badge/Actions_自动打包-2088FF?style=for-the-badge&logo=githubactions&logoColor=white)](../../actions)

</div>

---

> 📢 **这是什么？** 一个基于图像识别（截图 → OCR/HSV → 模拟按键）的后台挂机工具。
> 不读内存、不改游戏文件，游戏窗口可以最小化到后台让它自己刷。
> fork 自 [BnanZ0/ok-duet-night-abyss](https://github.com/BnanZ0/ok-duet-night-abyss)，但 UI 和任务全部按个人习惯重构。

---

## 🗂️ 里面有什么

### ⚔️ 全自动委托 —— 挂机核心

> 四个任务共享同一套防崩骨架，主打一个 **永不自停**：
> 弹窗残留用跳变沿计数防虚计 · 超时看门狗自动放弃重开 · 失败自动重进 · 结算自动点「再次进行」· 委托手册倍率书自动选用（带点击校验重试）

| 任务 | 一句话 |
|:---|:---|
| 🛡️ **自动无尽扼守** | OCR 找「前往目标点」自己走过去，到防御点后按键宏放技能挂机，刷几次填 0 = 无限刷 |
| 🗺️ **自动无尽探险** | 小地图识别 + 分图走位，F 交互 + 巧手解锁原地放技能，支持路线录制回放 |
| 🕊️ **自动调停** | 本项目原创：录制路线走到装置 → F 暴露引信 → 快速破解 → Q 技能打大烟花 → 绿标出现秒按 Z 撤离 |
| 📮 **自动驱离** | 驱离委托全流程，连密函奖励确认都帮你点 |

### ⚡ 实时触发

`自动拾取` · `自动跳过对话` · `关卡按键宏` · `自动重开关卡`

### 🧰 配套工具

- **委托路线录制器** `route_recorder.py` —— 进游戏人肉走一遍，录下来的路线存进 `mod/endless_routes/`，任务回放时又快又稳；没录的图自动退回 OCR 动态导航兜底
- **全局任务设定** —— 委托手册倍率书（100% / 200% / 800% / 2000%），可以指定第几轮用

## 🚦 自动调停是怎么跑的

```
 回放录制路线 ──► F 暴露引信 ──► 快速破解解密 ──► 放 Q 打大烟花
      │                                              │
      │ (没录制？OCR 动态导航兜底)                     ▼
      │                                    左上角绿标「可前往撤离点」
      │                                              │
      ▼                                              ▼
 结算 ──► 「再次进行」 ◄──────────────────────── 按 Z 传送撤离
      │
      ▼
 选倍率书 ──► 下一局 …（无限循环，永不自停）
```

## 🖥️ 运行环境

| 需求 | 说明 |
|:---|:---|
| 系统 | Windows |
| 游戏分辨率 | 1600x900 或更高（16:9），简体中文 |
| 游戏窗口 | 可以后台，但**不能最小化**（脚本要后台出帧识别） |
| 画质设置 | 关显卡滤镜 / 锐化，默认亮度、UI 缩放 100%，勿熄屏锁屏 |

## 🚀 运行

**方式一：下载安装包（推荐）**

去 [Releases](../../releases) 页下载 `dnaga-win32-setup.exe`，装完即用。
每个新版本都是 GitHub Actions 自动打包的。

**方式二：源码运行**

```bash
pip install -r requirements.txt
python main.py          # 正式版
python main_debug.py    # 调试版（详细日志）
```

**快速上手三步**：
1️⃣ 程序里配好「任务设定 → 委托手册」 → 2️⃣ 进游戏停在委托详情页 → 3️⃣ 启动任务，然后该干嘛干嘛去 ☕

## 🤝 相关项目

基于 [ok-script](https://github.com/ok-oldking/ok-script) 框架的同类项目，都值得一看：

[鸣潮](https://github.com/ok-oldking/ok-wuthering-waves) ·
[少前2](https://github.com/ok-oldking/ok-gf2) ·
[星铁](https://github.com/Shasnow/ok-starrailassistant) ·
[星痕共鸣](https://github.com/Sanheiii/ok-star-resonance) ·
[二重螺旋（上游）](https://github.com/BnanZ0/ok-duet-night-abyss)

## ⚖️ 免责声明 & 协议

- 本软件开源免费（**AGPL-3.0**），遇到有人拿它收费请直接退款，与我们无关
- 仅通过识别现有 UI 与游戏交互，不修改任何游戏文件
- 依据[《二重螺旋》公平游戏宣言](https://dna.yingxiong.com/#/news/list?id=14453&type=2523)，使用第三方工具可能导致**账号封禁** —— 请充分了解并自愿承担风险
- 本项目基于 [BnanZ0/ok-duet-night-abyss](https://github.com/BnanZ0/ok-duet-night-abyss) 修改，感谢原作者与 ok-script 框架的贡献

---

<div align="center">

**🧬 Make OKDNA Great Again!**

*为自由而刷，为热爱而改。*

</div>
