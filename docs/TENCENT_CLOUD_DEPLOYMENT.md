# 在腾讯云部署 ResearchPilot

本文按 **腾讯云 CVM，Ubuntu 24.04，已有 PostgreSQL 数据库** 部署实验室工作台。前端、API 和 Worker 都放在这台服务器上。服务器安装 Node.js、执行 `npm ci` 和 `npm run build`，由 Nginx 提供构建产物并代理 API。

准备一个能在服务器终端执行命令且有 `sudo` 权限的非 root 账号，以及 CVM 公网 IP 和已有数据库的连接信息。下文以 `ubuntu` 为登录账号、`research.example.com` 为可选的域名示例。应用连接到现有数据库并按需补齐表。已有资料的迁移参见 [实验室工作台的备份与恢复说明](LAB_WORKSPACE.md#备份与恢复演练)。

## 1. 配置域名与安全组

使用域名时，在腾讯云控制台把 A 记录指向 CVM 公网 IPv4。按访问方式配置 CVM 的安全组入站规则。 [腾讯云安全组说明](https://cloud.tencent.com/document/product/213/15377)

| TCP 端口 | 来源 | 用途 |
| --- | --- | --- |
| 22 | 运维人员的公网 IP | SSH |
| 80 | 公网 | HTTPS 证书验证，或使用默认端口访问 HTTP 工作台 |
| 443 | 公网 | 通过 HTTPS 访问工作台 |
| 自选 HTTP 端口，如 8080 | 工作台用户的公网 IP | 通过 HTTP 访问工作台 |

API 的 `8001` 仅绑定 `127.0.0.1`。PostgreSQL 沿用已有地址和端口，同机可使用回环地址，独立数据库可使用内网地址。应用服务器还需能访问系统软件源、Node.js 下载站、npm、PyPI 和所选模型服务。中国大陆地域的服务器使用域名对外提供网站服务时，按腾讯云指引完成 ICP 备案后再上线。 [腾讯云备案说明](https://cloud.tencent.com/document/api/243/19630)

## 2. 从 Mac 上传代码

### 本机 SSH 连不上时，用浏览器上传单文件

在 Mac 项目目录执行下列命令，打包当前提交。先检查 `git status --short`，确认待部署改动已提交。Git bundle 包含提交的代码和 Git 元数据，复用第 3 节的克隆命令。

```bash
mkdir -p outputs/deploy
git bundle create outputs/deploy/ResearchPilot.bundle HEAD "$(git symbolic-ref --quiet HEAD)"
shasum -a 256 outputs/deploy/ResearchPilot.bundle
```

选择与你的实例相符的传输方式。

- **CVM 可以通过 OrcaTerm 登录**。在腾讯云实例页打开 OrcaTerm，使用工具栏里的文件管理上传。 [CVM 登录文档](https://cloud.tencent.com/document/product/213/5436) · [OrcaTerm 文件管理](https://cloud.tencent.com/document/product/1665/84580/)
- **轻量应用服务器**。在实例详情的「文件管理」中上传，选择部署账号能读取的目标目录。 [轻量应用服务器文件管理](https://cloud.tencent.com/document/product/1207/127300)
- **只有云控制台可用**。可先上传到私有 COS 存储桶，生成短时下载链接，再从服务器下载。腾讯云 VNC 控制台可用于执行命令，已在线的自动化助手也可执行下载命令。自动化助手的直接上传限 36 KB，超过这个大小时使用 COS。 [COS 下载文档](https://cloud.tencent.com/document/product/436/14115) · [VNC 登录文档](https://cloud.tencent.com/document/product/213/35701) · [自动化助手上传限制](https://cloud.tencent.com/document/product/1340/72845)

通过浏览器把文件上传到部署账号的主目录后，在服务器上将它放到第 3 节使用的位置。将示例源文件名换成实际上传的文件名。

```bash
install -d -m 700 "$HOME/rp-release"
install -m 600 "$HOME/ResearchPilot.bundle" "$HOME/rp-release/source.bundle"
sha256sum "$HOME/rp-release/source.bundle"
```

若使用 COS，有交互式终端时可用下面的命令下载。复制的是对象详情里的带签名临时链接。若系统还没有 `curl`，先执行第 3 节的系统软件安装命令。

```bash
(
  set -e
  umask 077
  install -d -m 700 "$HOME/rp-release"
  IFS= read -r -s -p 'COS 临时下载链接：' RP_DOWNLOAD_URL
  printf '\n'
  curl --fail --silent --show-error --proto '=https' \
    --output "$HOME/rp-release/source.bundle.part" "$RP_DOWNLOAD_URL"
  mv "$HOME/rp-release/source.bundle.part" "$HOME/rp-release/source.bundle"
  sha256sum "$HOME/rp-release/source.bundle"
)
```

核对服务器与 Mac 输出的 SHA-256 一致后，从第 3 节继续。前端仍在服务器安装依赖和构建。

### 可以通过 SSH 上传时

这一步在 **Mac 的项目目录**执行。Git bundle 提供版本快照所需的 Git 元数据，补丁和新增文件包包含当前工作树的改动。先核对 `git status --short`，确认列表只包含要部署的项目文件。项目已忽略本机的 `.env`、依赖、论文和运行数据。

将 `ubuntu@你的服务器公网IP` 改为实际 SSH 地址。

```bash
cd ~/PycharmProjects/ResearchAgentNew
git status --short

(
  set -e
  RP_SERVER='ubuntu@你的服务器公网IP'
  RP_RELEASE="$(mktemp -d)"
  RP_BRANCH="$(git symbolic-ref --quiet HEAD)"

  git bundle create "$RP_RELEASE/source.bundle" HEAD "$RP_BRANCH"
  git diff --binary HEAD > "$RP_RELEASE/worktree.patch"
  git ls-files --others --exclude-standard -z > "$RP_RELEASE/new-files.list"
  tar -czf "$RP_RELEASE/new-files.tar.gz" --null -T "$RP_RELEASE/new-files.list"

  ssh "$RP_SERVER" 'install -d -m 700 "$HOME/rp-release"'
  scp "$RP_RELEASE"/{source.bundle,worktree.patch,new-files.tar.gz} "$RP_SERVER:rp-release/"
)
```

上传成功后，登录服务器。后面的命令都在这个 **服务器 SSH 终端**执行。

```bash
ssh ubuntu@你的服务器公网IP
```

## 3. 安装服务器依赖并展开代码

设置实际域名。建议在同一个 SSH 终端完成首次部署，后面的命令会继续使用 `RP_DOMAIN` 和 `RP_USER`。

```bash
RP_DOMAIN='research.example.com'
RP_USER="$(id -un)"

sudo apt-get update
sudo apt-get install -y git curl ca-certificates xz-utils nano python3-venv \
  postgresql-client nginx certbot python3-certbot-nginx
sudo systemctl enable --now nginx

sudo install -d -m 755 -o "$RP_USER" -g "$(id -gn)" /opt/researchpilot
sudo install -d -m 700 -o "$RP_USER" -g "$(id -gn)" /var/lib/researchpilot/lab

git clone "$HOME/rp-release/source.bundle" /opt/researchpilot
cd /opt/researchpilot
if [ -s "$HOME/rp-release/worktree.patch" ]; then
  git apply "$HOME/rp-release/worktree.patch"
fi
if [ -f "$HOME/rp-release/new-files.tar.gz" ]; then
  tar -xzf "$HOME/rp-release/new-files.tar.gz"
fi
git status --short --branch

python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

## 4. 在服务器上安装 Node.js 并构建前端

前端要求 Node.js 22.6 或更高版本。下面安装 Node.js 22 系列，选择与服务器匹配的官方 x64 或 ARM64 包，并用发布的 SHA-256 校验下载内容。 [Node.js 22 官方发布目录](https://nodejs.org/download/release/latest-v22.x/)

```bash
(
  set -euo pipefail
  case "$(uname -m)" in
    x86_64) RP_NODE_ARCH=x64 ;;
    aarch64|arm64) RP_NODE_ARCH=arm64 ;;
    *) printf '此安装步骤支持 x64 和 ARM64。\n' >&2; exit 1 ;;
  esac

  RP_NODE_RELEASE='https://nodejs.org/download/release/latest-v22.x'
  RP_NODE_TMP="$(mktemp -d)"
  cd "$RP_NODE_TMP"
  curl -fsSLO "$RP_NODE_RELEASE/SHASUMS256.txt"
  RP_NODE_TAR="$(awk -v suffix="linux-$RP_NODE_ARCH.tar.xz" '$2 ~ ("-" suffix "$") { print $2; exit }' SHASUMS256.txt)"
  test -n "$RP_NODE_TAR"
  curl -fsSLO "$RP_NODE_RELEASE/$RP_NODE_TAR"
  awk -v file="$RP_NODE_TAR" '$2 == file' SHASUMS256.txt | sha256sum --check --strict

  sudo install -d -m 755 /opt/researchpilot-node
  sudo tar --no-same-owner --strip-components=1 -xJf "$RP_NODE_TAR" -C /opt/researchpilot-node
)

export PATH="/opt/researchpilot-node/bin:$PATH"
node --version
npm --version
```

在服务器上按锁文件安装前端依赖并构建。将构建产物发布到 Nginx 的静态目录。

```bash
(
  set -e
  cd /opt/researchpilot/web
  npm ci --include=dev --include=optional
  VITE_LAB_MODE=true VITE_API_BASE_URL=/api/v1 npm run build
  test -s dist/index.html
  sudo install -d -m 755 /var/www/researchpilot
  sudo cp -a dist/. /var/www/researchpilot/
)
```

`VITE_API_BASE_URL=/api/v1` 使浏览器经过同一个 HTTPS 域名调用 API。

如果旧版部署提示 `Cannot find module @rollup/rollup-linux-x64-gnu`，使用与待部署代码同版的 `web/package.json` 和修复后的 `web/package-lock.json` 一起更新服务器，再重跑上面的构建命令。修复版锁文件包含 Linux 的 Rollup 和 esbuild 原生包。

如果 `npm ci` 报 `EUSAGE`，并列出 `Invalid` 或 `Missing` 的依赖版本，先备份服务器上现有的这两个文件，再从同一份经验证的代码取出两个文件一起替换。升级依赖时，在部署前验证并一起交付这两个文件。

## 5. 连接已有数据库并准备应用表

### 配置连接

在服务器上打开项目根目录的 `.env`，用现有 PostgreSQL 地址、端口、用户名、密码和数据库名填写 `DATABASE_URL`。已有 `.env` 时直接编辑对应项，保留原来的模型配置。已有实验室数据时，沿用与该数据库配套的状态目录。

```bash
cd /opt/researchpilot
umask 077
touch .env
chmod 600 .env
nano .env
```

配置示例。数据库不在本机时，将 `127.0.0.1:5432` 换成实际地址和端口。密码中的特殊字符需做 URL 编码。如果应用已有专用 schema，保留连接串里的 `search_path`。

```dotenv
DATABASE_URL=postgresql+psycopg://已有用户名:已有密码@127.0.0.1:5432/已有数据库名
RESEARCHPILOT_LAB_MODE=true
RESEARCHPILOT_LAB_ORIGIN=https://research.example.com
RESEARCHPILOT_LAB_STATE_DIR=/var/lib/researchpilot/lab

LLM_PROVIDER=openai
LLM_MODEL=
LLM_API_KEY=
LLM_BASE_URL=
STRUCTURED_OUTPUT_METHOD=json_schema
```

### 预检表结构

在启动服务前执行下面的只读检查。它显示实际连接的数据库和 schema，以及缺少的表或列。不输出数据库密码。

```bash
cd /opt/researchpilot
.venv/bin/python - <<'PY'
import os

from dotenv import load_dotenv
from sqlalchemy import inspect, text

from storage.database import make_db
from storage.lab_backup import application_tables

load_dotenv('.env')
engine, _ = make_db(os.environ['DATABASE_URL'])
try:
    with engine.begin() as conn:
        conn.execute(text('SET TRANSACTION READ ONLY'))
        database, schema = conn.execute(text('SELECT current_database(), current_schema()')).one()
        print(f'数据库={database}，schema={schema}')
        inspector = inspect(conn)
        missing_tables, missing_columns = [], []
        for table in application_tables():
            if not inspector.has_table(table.name, schema=schema):
                missing_tables.append(table.name)
                continue
            actual = {column['name'] for column in inspector.get_columns(table.name, schema=schema)}
            missing_columns.extend(f'{table.name}.{column.name}' for column in table.columns if column.name not in actual)
        print('缺少的表', ', '.join(missing_tables) or '无')
        print('已有表缺少的列', ', '.join(missing_columns) or '无')
        if missing_columns:
            raise SystemExit(1)
finally:
    engine.dispose()
PY
```

确认数据库和 schema 正确后，补齐缺少的表。建表账号需要该 schema 的建表权限。三条命令分别补齐文献库、运行溯源和实验室表，并初始化缺少的会议期刊目录。

```bash
.venv/bin/python -m storage.init_db &&
.venv/bin/python -m storage.init_runtime_versions &&
.venv/bin/python manage_lab.py init
```

上面三个命令仅创建缺表。若预检发现已有表缺列，或已知旧库的字段类型、约束或默认值不同，先备份并按实际差异拟定 `ALTER TABLE`。在测试库验证数据回填和约束，再到目标库执行对应迁移，最后重跑预检。`lab_memory_consent` 和 `lab_invitations` 可由 `manage_lab.py init` 补建。预检只核对表和列是否存在。

### 准备登录账号

已有实验室管理员时，继续使用原账号。首次启用实验室且没有管理员时，执行下列命令。第一条会提示输入两遍密码。

```bash
.venv/bin/python manage_lab.py create-member lab_admin
.venv/bin/python manage_lab.py set-member-role lab_admin admin
```

管理员登录后，可从「设置 → 实验室成员邀请」给新成员发邀请码。已有实例升级时先在原 schema 运行 `manage_lab.py init`，再重建前端并重启服务。 [邀请注册步骤](LAB_WORKSPACE.md#邀请新成员注册)

## 6. 由 systemd 启动 API 和 Worker

两项服务使用同一个系统账号、工作目录和 `.env`。API 监听本机 `8001`，Worker 从实验室队列执行任务。

```bash
for RP_COMPONENT in api worker; do
  case "$RP_COMPONENT" in
    api) RP_EXEC='/opt/researchpilot/.venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 8001' ;;
    worker) RP_EXEC='/opt/researchpilot/.venv/bin/python manage_lab.py worker' ;;
  esac

  sudo tee "/etc/systemd/system/researchpilot-${RP_COMPONENT}.service" >/dev/null <<EOF
[Unit]
Description=ResearchPilot ${RP_COMPONENT}
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=${RP_USER}
WorkingDirectory=/opt/researchpilot
ExecStart=${RP_EXEC}
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
done

sudo systemctl daemon-reload
sudo systemctl enable --now researchpilot-api researchpilot-worker
sudo systemctl is-active researchpilot-api researchpilot-worker
curl -fsS http://127.0.0.1:8001/api/v1/auth/me
```

预期两个服务均显示 `active`，最后一个命令返回包含 `"enabled":true` 的 JSON。若刚启动时 API 尚未就绪，等数秒再执行 `curl`。

提交科研对话时，API 还需要读取当前 Git 版本。如果出现 `RUNTIME_GIT_UNAVAILABLE` 或日志中的 `git rev-parse HEAD` 退出码 128，检查服务账号、工作目录和仓库归属。

```bash
RP_API_USER="$(systemctl show researchpilot-api -p User --value)"
systemctl show researchpilot-api researchpilot-worker -p User -p WorkingDirectory
stat -c '%U:%G %a %n' /opt/researchpilot /opt/researchpilot/.git
sudo -u "${RP_API_USER:-root}" -H git -C /opt/researchpilot rev-parse --verify HEAD
```

若 Git 提示 `dubious ownership`，优先使用与服务账号归属一致的部署工作副本。若工作副本由受信任的部署账号维护，且项目目录和 `.git` 仅允许受信任的账号写入，可以用系统级 Git 配置明确指定这个目录，供 API 和 Worker 共用。交互命令中的 `-H` 使用服务账号的登录目录，systemd 的环境可能与之不同。

```bash
sudo git config --system --get-all safe.directory | grep -Fxq /opt/researchpilot ||
  sudo git config --system --add safe.directory /opt/researchpilot
sudo -u "${RP_API_USER:-root}" -H git -C /opt/researchpilot rev-parse --verify HEAD
```

用浏览器提交一条新的科研对话，检查 API 是否成功入队以及 Worker 是否开始执行。若 Git 提示 `not a git repository`，核对部署是否包含可读取的 `.git` 和已有提交。

## 7. 配置 Nginx 和访问方式

Nginx 提供服务器上构建的页面，`/api/` 请求原样转发到回环地址的 API。`.env` 中的 `RESEARCHPILOT_LAB_ORIGIN` 填写浏览器实际使用的来源。

### 使用域名

将 `RP_DOMAIN` 设为实际域名。

```bash
sudo tee /etc/nginx/sites-available/researchpilot >/dev/null <<EOF
server {
    listen 80;
    server_name ${RP_DOMAIN};
    root /var/www/researchpilot;
    index index.html;
    client_max_body_size 25m;

    location /api/ {
        proxy_pass http://127.0.0.1:8001;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_read_timeout 600s;
    }

    location / {
        try_files \$uri \$uri/ /index.html;
    }
}
EOF

sudo ln -sfn /etc/nginx/sites-available/researchpilot /etc/nginx/sites-enabled/researchpilot
sudo nginx -t
sudo systemctl reload nginx
```

确认 DNS 已指向 CVM，公网 TCP 80 已放行后签发证书。Certbot 会提示填写邮箱并配置 HTTPS 跳转。 [Certbot Nginx 指南](https://certbot.eff.org/instructions?os=snap&ws=nginx)

```bash
sudo certbot --nginx --redirect -d "$RP_DOMAIN"
curl -fsS "https://$RP_DOMAIN/api/v1/auth/me"
sudo certbot renew --dry-run
```

### 使用公网 IP 和 HTTP

在 `/opt/researchpilot/.env` 中填写以下设置。把示例 IP 和端口换成浏览器实际使用的值。默认 HTTP 端口 80 可以省略。

```dotenv
RESEARCHPILOT_LAB_MODE=true
RESEARCHPILOT_LAB_ORIGIN=http://203.0.113.10:8080
RESEARCHPILOT_LAB_ALLOW_INSECURE_HTTP=true
```

沿用上一节的 Nginx 站点配置，将 `server_name` 设为实际公网 IP，将 `listen 80;` 换成实际的 HTTP 端口，例如 `listen 8080;`。保留 `/api/` 到 `127.0.0.1:8001` 的代理，放行 Nginx 使用的端口。完成前端构建并发布后，执行以下命令，验收通过后用浏览器打开 `RESEARCHPILOT_LAB_ORIGIN` 对应的地址并登录。

```bash
sudo nginx -t && sudo systemctl reload nginx
sudo systemctl restart researchpilot-api researchpilot-worker
curl -fsS --retry 5 --retry-connrefused --retry-delay 2 \
  http://127.0.0.1:8001/api/v1/auth/me
```

HTTP 会明文传输账号密码、会话和研究数据。日后切换到 HTTPS 时，将该开关设为 `false`，把 `RESEARCHPILOT_LAB_ORIGIN` 改为 HTTPS 地址，并按相应步骤配置 Nginx、重启服务。

### 只有公网 IPv4 时使用 HTTPS

使用固定公网 IPv4 时，可申请 IP 证书。这里使用 TCP 443 提供页面，TCP 80 用于签发和续期验证。先在腾讯云安全组和服务器防火墙放行这两个端口。确认 `certbot --version` 为 5.4 或以上，旧版可参照官方安装步骤升级。以下命令使用本项目的 Nginx 站点配置，已有同名站点时先备份该配置。 [IP 证书签发说明](https://letsencrypt.org/2026/03/11/shorter-certs-certbot) · [Certbot 安装步骤](https://certbot.eff.org/instructions?os=snap&ws=nginx)

在 `/opt/researchpilot/.env` 中将 `RESEARCHPILOT_LAB_ORIGIN` 设为 `https://实际公网IP`。将下面的示例 IP 一并替换，再在腾讯云终端运行。

```bash
(
  set -e
  RP_PUBLIC_IP='203.0.113.10'
  RP_SITE=/etc/nginx/sites-available/researchpilot
  RP_CERTBOT="$(command -v certbot)"

  sudo install -d -m 755 /var/www/researchpilot-acme
  sudo tee "$RP_SITE" >/dev/null <<EOF
server {
    listen 80;
    server_name ${RP_PUBLIC_IP};
    location ^~ /.well-known/acme-challenge/ { root /var/www/researchpilot-acme; }
    location / { return 404; }
}
EOF
  sudo ln -sfn "$RP_SITE" /etc/nginx/sites-enabled/researchpilot
  sudo nginx -t
  sudo systemctl reload nginx

  sudo "$RP_CERTBOT" certonly --webroot -w /var/www/researchpilot-acme \
    --ip-address "$RP_PUBLIC_IP" --cert-name researchpilot-ip \
    --preferred-profile shortlived --deploy-hook 'systemctl reload nginx'

  sudo tee -a "$RP_SITE" >/dev/null <<EOF

server {
    listen 443 ssl default_server;
    server_name ${RP_PUBLIC_IP};
    ssl_certificate /etc/letsencrypt/live/researchpilot-ip/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/researchpilot-ip/privkey.pem;
    root /var/www/researchpilot;
    index index.html;
    client_max_body_size 25m;

    location /api/ {
        proxy_pass http://127.0.0.1:8001;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_read_timeout 600s;
    }

    location / { try_files \$uri \$uri/ /index.html; }
}
EOF
  sudo nginx -t
  sudo systemctl reload nginx
  sudo systemctl restart researchpilot-api
  curl -fsS --retry 5 --retry-connrefused --retry-delay 2 \
    http://127.0.0.1:8001/api/v1/auth/me
  sudo "$RP_CERTBOT" renew --cert-name researchpilot-ip --dry-run
  systemctl list-timers --all '*certbot*'
)
```

从客户端浏览器访问 `https://实际公网IP`，确认页面可以登录。IP 证书约六天有效，需确认 Certbot 的续期任务已启用。若服务器的 443 已有默认 HTTPS 站点，可以给 ResearchPilot 选一个空闲的 HTTPS 端口，同时修改 Nginx 的 `listen`、安全组，以及 `.env` 中来源的端口。签发和续期的验证仍使用 80。 [端口与验证规则](https://letsencrypt.org/docs/challenge-types/) · [Nginx 默认证书规则](https://nginx.org/en/docs/http/configuring_https_servers.html#sni)

## 8. 登录并验收

1. 在浏览器访问配置好的工作台地址，用 `lab_admin` 登录。如果应用报来源不匹配，核对地址栏的协议、主机和端口与 `RESEARCHPILOT_LAB_ORIGIN` 是否一致。
2. 打开 **设置 → 模型配置**。使用 Ollama 时分别填写模型服务的 IP、端口、协议和模型标识。使用 **闭源模型 API（OpenAI 兼容）** 时填写服务商的 HTTPS 基础地址、模型标识和 API Key。
3. 保存后先做一次普通对话检测，再用内置样例检查结构化输出与原文引用。模型请求由 CVM 发出，模型端口需允许这台 CVM 访问。
4. 确认任务中心中的检测任务结束。可用两个成员账号验证各自任务的可见范围。创建普通成员用 `.venv/bin/python manage_lab.py create-member lab_bob`。

查看服务、队列状态和日志。

```bash
cd /opt/researchpilot
sudo systemctl status researchpilot-api researchpilot-worker nginx --no-pager
sudo journalctl -u researchpilot-api -u researchpilot-worker -n 100 --no-pager
.venv/bin/python manage_lab.py status
```

## 迁入本地论文

源码部署包与文献迁移包分别上传。若已经准备好 `ResearchPilot-papers-51f164f.tar.gz`，可先完成第 5 节初始化，再导入文献，最后启动 API 和 Worker。文献包包含论文正文和 PDF，传输时使用实例文件管理或私有 COS 存储桶。较大的包可优先通过 COS 传输。 [COS 上传与下载](https://cloud.tencent.com/document/product/436/30740)

下列命令假定论文包保存在云端的 `~/rp-release`。先核对 SHA-256。第一个 Python 命令检查文件和目标库，第二个命令写入数据。为保留原有论文和证据编号，导入要求目标文献库为空。已有数据库中若已存有论文，预检会拒绝整包导入，现有记录应通过逐篇匹配和导入处理。

```bash
mkdir -p "$HOME/rp-release/papers-import"
sha256sum "$HOME/rp-release/ResearchPilot-papers-51f164f.tar.gz"
tar -xzf "$HOME/rp-release/ResearchPilot-papers-51f164f.tar.gz" -C "$HOME/rp-release/papers-import"

cd /opt/researchpilot
.venv/bin/python "$HOME/rp-release/papers-import/import_library.py"
.venv/bin/python "$HOME/rp-release/papers-import/import_library.py" --apply
```

导入完成后打开云端文献库，核对论文数和 PDF 页码。账号、任务和分析历史有独立的 [备份与恢复说明](LAB_WORKSPACE.md#备份与恢复演练)。

## 后续维护

### 按 Git 版本更新整个程序

常规更新使用一个已测试的 Git 提交，同时包含后端、前端和锁文件。服务器可以从 GitHub 拉取已发布的版本，也可以通过腾讯云文件管理上传第 2 节生成的 Git bundle。前端仍在云端构建，继续使用原有 `.env`、PostgreSQL、实验室状态目录和 Nginx 配置。

在云端核对发布包的 SHA-256。以下示例假定它已上传到 `~/rp-release/`，目标分支为 `main`。使用 GitHub 时，将 `git bundle verify` 和 `git fetch` 两行换成 `git fetch origin main`，并确认 `origin` 是项目的 GitHub 地址。

```bash
cd /opt/researchpilot
git status --short
git bundle verify "$HOME/rp-release/ResearchPilot.bundle"
git fetch "$HOME/rp-release/ResearchPilot.bundle" refs/heads/main
git log -1 --oneline FETCH_HEAD
git merge-base --is-ancestor HEAD FETCH_HEAD
```

核对 `FETCH_HEAD` 的提交号与发布版本一致，并记下完整提交号。对于手动应用过补丁的服务器，先核对并保留这些工作树改动，再合入正式版本。确认工作树清理完成后再进入维护窗口。

### 切换与验收

在切换前暂停接收，检查队列排空，并记录当前提交号。继续沿用原实验室数据库和状态目录。 [实验室队列与备份说明](LAB_WORKSPACE.md#日额度用量和任务接收)

```bash
cd /opt/researchpilot
git rev-parse HEAD
env -u DATABASE_URL .venv/bin/python manage_lab.py pause-intake
env -u DATABASE_URL .venv/bin/python manage_lab.py status
```

队列排空后执行下列步骤，将 `RP_TARGET` 换成预检时确认的完整提交号。若失败，保留命令输出和旧提交号，核对代码、依赖或表结构后再启用服务。

```bash
(
  set -e
  cd /opt/researchpilot
  export PATH="/opt/researchpilot-node/bin:$PATH"
  RP_TARGET='预检确认的完整提交号'
  git merge-base --is-ancestor HEAD "$RP_TARGET"
  if [ -n "$(git status --porcelain)" ]; then
    printf '请先核对服务器上未提交的部署改动。\n' >&2
    exit 1
  fi

  sudo systemctl stop researchpilot-api researchpilot-worker
  git merge --ff-only "$RP_TARGET"
  .venv/bin/python -m pip install -r requirements.txt
  env -u DATABASE_URL .venv/bin/python -m storage.init_db
  env -u DATABASE_URL .venv/bin/python -m storage.init_runtime_versions
  env -u DATABASE_URL .venv/bin/python manage_lab.py init

  cd web
  npm ci --include=dev --include=optional
  VITE_LAB_MODE=true VITE_API_BASE_URL=/api/v1 npm run build
  test -s dist/index.html
  sudo cp -a dist/. /var/www/researchpilot/

  sudo systemctl start researchpilot-api researchpilot-worker
  sudo systemctl is-active researchpilot-api researchpilot-worker
  curl -fsS --retry 5 --retry-connrefused --retry-delay 2 \
    http://127.0.0.1:8001/api/v1/auth/me
)
```

在浏览器检查登录、文献库和 PDF 预览后，从 `/opt/researchpilot` 执行 `env -u DATABASE_URL .venv/bin/python manage_lab.py resume-intake`。回退时使用已记录的旧提交及其依赖和前端构建产物，并核对数据库结构是否仍与旧程序兼容。

需要迁移论文、PDF 和已有任务时，按 [实验室备份与恢复说明](LAB_WORKSPACE.md#备份与恢复演练) 核对数据库、成员状态和文档来源。恢复时重新配置所需模型凭据。
