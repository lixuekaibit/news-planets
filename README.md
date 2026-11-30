# News Planets

将每天关注的科技资讯转化为可交互的 3D 宇宙星球。后端在本地通过 Python FastAPI 定时抓取多源热点并调用本地 agy CLI 完成 AI 摘要与精选，再通过 Cloudflare Tunnel 安全映射到你的个人域名。

## 功能特性

- 5 颗预置 3D 资讯星球：AI 前沿、开发开源、产品设计、科技商业、中文社区，支持在 `backend/config/sources.yaml` 中自由增删。
- 实时 3D 宇宙场景：基于 React Three Fiber 与 Three.js 构建程序化纹理星球、Fresnel 大气光晕、星环轨道与平滑镜头聚焦。
- 本地零费用 AI 精选：通过非交互沙箱模式调用本地 `agy` CLI，使用 JSON Schema 强制输出中文标题、简短摘要、热度评分与标签；未检测到 `agy` 时自动降级展示原始内容。
- 历史回看与全星系检索：支持按日期切换历史日报、`Cmd/Ctrl + K` 跨星球关键词搜索以及后台异步手动刷新。
- 私人访问安全防护：默认仅监听 `127.0.0.1`，内置访问口令 Cookie 会话认证、管理密钥常量时间校验、刷新并发锁与冷却限制、真实客户端 IP 限流及安全响应头。

## 快速开始

### 1. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，至少修改以下安全密钥：

- `APP_ACCESS_TOKEN`：私人访问口令，进入网页时输入。
- `ADMIN_API_KEY`：手动触发刷新接口的密钥。
- `SESSION_SECRET`：随机 32 字节十六进制字符串，用于签名登录 Cookie。

### 2. 安装依赖

```bash
uv sync --directory backend --extra dev
npm install --prefix frontend
```

### 3. 本地开发运行

```bash
chmod +x scripts/dev.sh scripts/start-tunnel.sh
./scripts/dev.sh
```

打开 `http://127.0.0.1:5173` 即可预览。

## 通过 Cloudflare Tunnel 安全暴露到个人域名

### 1. 打包前端并配置安全项

在 `.env` 中确认：

```env
HOST=127.0.0.1
PORT=8000
COOKIE_SECURE=true
```

打包前端后，FastAPI 会在单一端口 `127.0.0.1:8000` 同时托管前端页面与 API：

```bash
npm --prefix frontend run build
```

### 2. 启动隧道

方式 A：使用 Cloudflare Zero Trust 控制台创建的命名隧道（推荐，绑定自定义域名）

```bash
export CLOUDFLARE_TUNNEL_TOKEN="你的隧道Token"
./scripts/start-tunnel.sh
```

方式 B：临时测试隧道

```bash
./scripts/start-tunnel.sh
```

### 3. 开启 Cloudflare Access 零信任认证（强烈推荐）

1. 登录 Cloudflare Zero Trust 控制台，进入 Access -> Applications -> Add an application -> Self-hosted。
2. 填入你绑定的子域名，例如 `news.yourdomain.com`。
3. 添加 Allow 策略，仅允许你的个人邮箱通过一次性验证码或 GitHub 登录。
4. 如希望通过 Cloudflare Access 后免输本地口令，可在 `.env` 中设置 `TRUST_CLOUDFLARE_ACCESS=true`（务必确保服务仅监听 `127.0.0.1`）。

## 自定义资讯源

编辑 `backend/config/sources.yaml`，支持以下源类型：

- `rss`：标准 RSS / Atom 订阅源
- `hackernews`：Hacker News Top Stories API
- `github_trending`：GitHub Trending 页面解析
- `v2ex_hot`：V2EX 热门话题接口
- `html`：通用网页标题链接提取

保存后重启后端或点击「刷新热点」即可自动同步到数据库。
