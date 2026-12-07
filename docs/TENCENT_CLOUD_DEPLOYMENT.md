# 在腾讯云部署 ResearchPilot

本文按一台全新的 **腾讯云 CVM，Ubuntu 24.04** 部署实验室工作台。前端和后端都在这台服务器上。服务器安装 Node.js、执行 `npm ci` 和 `npm run build`，由 Nginx 提供构建产物并代理 API。PostgreSQL、API 和 Worker 也在同一台服务器上运行。

准备一个能通过 SSH 登录且有 `sudo` 权限的非 root 账号，以及一个用于访问网站的域名。下文以 `ubuntu` 为登录账号、`research.example.com` 为域名示例。首次部署会创建一套空的云端数据库。已有资料的迁移参见 [实验室工作台的备份与恢复说明](LAB_WORKSPACE.md#备份与恢复演练)。

## 1. 配置域名与安全组

在腾讯云控制台，把域名的 A 记录指向 CVM 公网 IPv4，然后在 CVM 的安全组中配置入站规则。 [腾讯云安全组说明](https://cloud.tencent.com/document/product/213/15377)

| TCP 端口 | 来源 | 用途 |
| --- | --- | --- |
| 22 | 运维人员的公网 IP | SSH |
| 80 | 公网 | 证书签发及跳转到 HTTPS |
| 443 | 公网 | 浏览器访问工作台 |

API 的 `8001` 仅绑定 `127.0.0.1`，PostgreSQL 使用本机 `5432`。服务器还需能访问系统软件源、Node.js 下载站、npm、PyPI 和所选模型服务。中国大陆地域的服务器使用域名对外提供网站服务时，按腾讯云指引完成 ICP 备案后再上线。 [腾讯云备案说明](https://cloud.tencent.com/document/api/243/19630)

## 2. 从 Mac 上传代码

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
sudo apt-get install -y git curl ca-certificates xz-utils openssl python3-venv \
  postgresql nginx certbot python3-certbot-nginx
sudo systemctl enable --now postgresql nginx

sudo install -d -m 755 -o "$RP_USER" -g "$(id -gn)" /opt/researchpilot
sudo install -d -m 700 -o "$RP_USER" -g "$(id -gn)" /var/lib/researchpilot/lab

git clone "$HOME/rp-release/source.bundle" /opt/researchpilot
cd /opt/researchpilot
if [ -s "$HOME/rp-release/worktree.patch" ]; then
  git apply "$HOME/rp-release/worktree.patch"
fi
tar -xzf "$HOME/rp-release/new-files.tar.gz"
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
  npm ci --include=dev
  VITE_LAB_MODE=true VITE_API_BASE_URL=/api/v1 npm run build
  test -s dist/index.html
  sudo install -d -m 755 /var/www/researchpilot
  sudo cp -a dist/. /var/www/researchpilot/
)
```

`VITE_API_BASE_URL=/api/v1` 使浏览器经过同一个 HTTPS 域名调用 API。

## 5. 创建数据库、服务端配置和管理员

以下代码块只在新实例上执行一次。它创建 PostgreSQL 角色和数据库，生成 URL 可用的随机密码，并以仅当前账号可读写的权限创建 `.env`。第一次登录后可以在设置页配置模型。

```bash
cd /opt/researchpilot
(
  set -e
  set -o noclobber
  umask 077
  test ! -e .env
  RP_DB_PASSWORD="$(openssl rand -hex 24)"

  {
    printf "CREATE ROLE researchpilot LOGIN PASSWORD '%s';\n" "$RP_DB_PASSWORD"
    printf 'CREATE DATABASE researchpilot OWNER researchpilot;\n'
  } | sudo -u postgres psql -v ON_ERROR_STOP=1

  cat > .env <<EOF
DATABASE_URL=postgresql+psycopg://researchpilot:${RP_DB_PASSWORD}@127.0.0.1:5432/researchpilot
RESEARCHPILOT_LAB_MODE=true
RESEARCHPILOT_LAB_ORIGIN=https://${RP_DOMAIN}
RESEARCHPILOT_LAB_STATE_DIR=/var/lib/researchpilot/lab

LLM_PROVIDER=openai
LLM_MODEL=
LLM_API_KEY=
LLM_BASE_URL=
STRUCTURED_OUTPUT_METHOD=json_schema
EOF

  .venv/bin/python -m storage.init_db
  .venv/bin/python -m storage.init_runtime_versions
  .venv/bin/python manage_lab.py init
)
```

创建管理员账号。第一条命令会提示输入两遍密码。此账号用于登录工作台并保存共享模型配置。

```bash
.venv/bin/python manage_lab.py create-member lab_admin
.venv/bin/python manage_lab.py set-member-role lab_admin admin
```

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

## 7. 配置 Nginx 和 HTTPS

Nginx 提供服务器上构建的页面，`/api/` 请求原样转发到回环地址的 API。配置中的 `RP_DOMAIN` 必须与 `.env` 的 HTTPS 来源一致。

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

## 8. 登录并验收

1. 在浏览器访问 `https://<你的域名>`，用 `lab_admin` 登录。如果应用报来源不匹配，核对地址栏的协议、域名与 `RESEARCHPILOT_LAB_ORIGIN`。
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

## 后续维护

前端更新后，在云服务器重新执行第 4 节的构建和静态文件发布命令。重新连接 SSH 后，可先执行 `export PATH="/opt/researchpilot-node/bin:$PATH"`。

更新后端代码前，先暂停接收并检查队列已排空。保持服务器上的 `.git`、`.env`、PostgreSQL 和实验室状态目录与部署版本配套。升级代码后，在原数据库增量运行第 5 节的三个初始化命令，重启 API 和 Worker，检查后恢复接收。 [实验室升级、队列与备份说明](LAB_WORKSPACE.md#日额度用量和任务接收)

```bash
cd /opt/researchpilot
.venv/bin/python manage_lab.py pause-intake
.venv/bin/python manage_lab.py status
```

队列排空、完成代码更新和建表后，执行：

```bash
sudo systemctl restart researchpilot-api researchpilot-worker
sudo systemctl is-active researchpilot-api researchpilot-worker
.venv/bin/python manage_lab.py resume-intake
```

需要迁移论文、PDF 和已有任务时，按 [实验室备份与恢复说明](LAB_WORKSPACE.md#备份与恢复演练) 核对数据库、成员状态和文档来源。恢复时重新配置所需模型凭据。
