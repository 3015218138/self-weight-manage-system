# daycheck 云部署说明

## 需要注册

第一阶段建议用 Render：

1. 注册 Render：https://render.com
2. 准备一个 GitHub 仓库，把本项目推上去。
3. 在 Render 新建 Web Service，连接这个仓库。

Render 配置：

- Build Command: `pip install -r requirements.txt`
- Start Command: `gunicorn server:app`

环境变量：

```env
SECRET_KEY=换成随机长字符串
DEEPSEEK_API_KEY=你的DeepSeek API Key
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_TIMEOUT=60
SESSION_COOKIE_SECURE=true
DAYCHECK_DB_PATH=/var/data/daycheck.db
```

## 当前数据库说明

当前代码已经支持注册、登录和多用户数据隔离，但数据库仍是 SQLite。

上线测试可以先用 Render 的持久磁盘或其他带持久文件系统的平台，并把 `DAYCHECK_DB_PATH` 指到持久磁盘路径，例如 `/var/data/daycheck.db`；正式多人长期使用建议下一步改 PostgreSQL。

## 本地运行

```bash
pip install -r requirements.txt
python3 server.py
```

打开：

```text
http://127.0.0.1:5000
```

## 创建或重置用户

自助注册已关闭。用管理员命令创建用户或重置密码：

```bash
python3 manage.py create-user user@example.com password123
python3 manage.py list-users
```
