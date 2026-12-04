# BJTU Course Checker（北交大课程平台每周作业与实验自动汇总）

自动登录北京交通大学 MIS 与「交大课程平台」，扫描当前学期全部课程在「课程考核」下的**作业**与**实验**，筛选出**未提交或尚未截止**的任务，并通过飞书群自定义机器人 Webhook 推送交互式汇总卡片。

## 功能特点

- 使用 Playwright 自动完成北交大统一身份认证（`sso.bjtu.edu.cn`）登录并进入「交大课程平台」
- 自动识别当前学期（`xqCode`）、抓取全部课程及各课程「课程考核 → 作业 / 实验」列表（可选包含「课程报告」）
- 仅汇总**未提交**或**尚未截止**的项目，按紧急程度分类并展示倒计时与补交截止时间
- 推送飞书交互式卡片（支持签名校验、超长自动分卡、登录/运行异常提醒）
- 遇到验证码时不尝试绕过，直接通过飞书提醒手动运行 `--headed` 刷新会话

## 1. 本地安装与配置

### 安装依赖

```bash
pip install -r requirements.txt
playwright install chromium
```

> 如果本机已安装 Google Chrome，脚本会优先直接复用本机 Chrome，也可免下载 Chromium。

### 配置环境变量

复制 `.env.example` 为 `.env` 并填写：

```bash
cp .env.example .env
```

```env
BJTU_USERNAME=你的学号
BJTU_PASSWORD=你的统一身份认证密码
FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx
FEISHU_WEBHOOK_SECRET=
```

> `.env`、`data/`（持久化浏览器会话）与 `logs/` 均已加入 `.gitignore`，不会被提交到 Git 仓库。

### 获取飞书群机器人 Webhook

1. 打开飞书，进入用于接收提醒的群（可建单人群）。
2. 点击 **群设置 → 群机器人 → 添加机器人 → 自定义机器人**。
3. 复制 **Webhook 地址** 填入 `FEISHU_WEBHOOK_URL`；若启用了「签名校验」，将密钥填入 `FEISHU_WEBHOOK_SECRET`。

## 2. 运行命令

```bash
# 1) 测试飞书 Webhook 是否连通
python bjtu_checker.py --test-feishu

# 2) 可视化窗口试运行（仅输出汇总，不推送飞书）
python bjtu_checker.py --headed --dry-run

# 3) 正式无头运行并推送飞书卡片
python bjtu_checker.py

# 4) 输出全部考核任务（含已提交且已截止项）
python bjtu_checker.py --all --dry-run

# 5) 接口变动时导出页面与 XHR 诊断信息到 logs/inspect_report.json
python bjtu_checker.py --headed --inspect --dry-run
```

## 3. 安全提示

- 切勿将 `.env` 提交到任何公开或私有仓库。
- 若部署到 GitHub Actions，请将账号、密码和飞书 Webhook 存入仓库的 **Settings → Secrets and variables → Actions**，并优先使用**私有仓库**。
