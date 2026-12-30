# 部署和运行指南

## 系统要求

- Python 3.7+
- Flask 2.0+
- SQLAlchemy
- Werkzeug

## 快速部署

### 1. 安装依赖
```bash
cd /Users/andy/Library/CloudStorage/SynologyDrive-mac/python/web3x
pip install -r requirements.txt
```

### 2. 运行应用
```bash
python3 app.py
```

### 3. 访问应用
打开浏览器并访问：
```
http://localhost:8000
```

## 完整使用流程

### 步骤 1: 注册账户
1. 在登录页面点击"注册"链接
2. 填写以下信息：
   - 用户名：任意唯一用户名
   - 邮箱：有效的邮箱地址
   - 密码：至少 6 位密码
3. 点击"注册"按钮

### 步骤 2: 登录
1. 返回登录页面
2. 输入注册的用户名和密码
3. 点击"登录"按钮
4. 成功登录后，页面会跳转到仪表板

### 步骤 3: 浏览购买页面
1. 在左侧导航栏点击"购买"
2. 你会看到 6 种不同的产品卡片
3. 每个产品卡片包含：
   - 产品图标
   - 产品名称
   - 产品描述
   - 产品价格
   - "立即购买"按钮

### 步骤 4: 进行购买
1. 在任意产品卡片上点击"立即购买"按钮
2. 按钮会显示加载动画："处理中..." 以及旋转的加载器
3. 等待 2-3 秒
4. 购买成功后，页面会显示成功提示框，包括：
   - 成功图标 ✓
   - 产品名称
   - 产品价格
   - "关闭"按钮

### 步骤 5: 关闭提示框
- 点击"关闭"按钮
- 或点击提示框外的区域
- 或等待自动关闭

## 数据库

### 自动初始化
应用启动时会自动：
1. 检查数据库是否存在
2. 如果不存在，创建数据库文件（users.db）
3. 创建 User 和 Order 表
4. 建立外键关系

### 数据库位置
```
/Users/andy/Library/CloudStorage/SynologyDrive-mac/python/web3x/users.db
```

### 查看数据库内容

#### 查看所有用户
```python
python3
>>> from app import app, User
>>> with app.app_context():
...     users = User.query.all()
...     for user in users:
...         print(f"用户: {user.username} ({user.email})")
```

#### 查看所有订单
```python
python3
>>> from app import app, Order, User
>>> with app.app_context():
...     orders = Order.query.all()
...     for order in orders:
...         user = User.query.get(order.user_id)
...         print(f"订单 {order.id}: {user.username} 购买了 {order.product_name} (¥{order.price})")
```

#### 查看特定用户的订单
```python
python3
>>> from app import app, User, Order
>>> with app.app_context():
...     user = User.query.filter_by(username='testuser').first()
...     if user:
...         orders = Order.query.filter_by(user_id=user.id).all()
...         for order in orders:
...             print(f"订单 {order.id}: {order.product_name}")
```

## 端口配置

### 当前配置
```python
# app.py
if __name__ == '__main__':
    app.run(debug=True, port=8000)
```

### 更改端口
如需使用其他端口，编辑 `app.py` 的最后两行：
```python
if __name__ == '__main__':
    app.run(debug=True, port=YOUR_PORT_NUMBER)
```

## 环境变量配置

### 修改 SECRET_KEY
编辑 `app.py` 中的第 9 行：
```python
app.config['SECRET_KEY'] = 'your-secure-secret-key-here'
```

### 修改数据库路径
编辑 `app.py` 中的第 10 行：
```python
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///your_db_path/users.db'
```

### 工单邮件提醒

在部署目录的 `.env` 中填入 Gmail 发件地址和应用专用密码，然后重启 Web3X 服务使配置生效。

```dotenv
GMAIL_SMTP_USERNAME=your-account@gmail.com
GMAIL_SMTP_APP_PASSWORD=your-app-password
# 可选。设置后，所有客服回复提醒发送至此地址。
GMAIL_SMTP_RECIPIENT=
# 可选。收到用户工单消息后，向此地址发送管理员提醒。
GMAIL_SMTP_ADMIN_RECIPIENT=
```

服务通过 `smtp.gmail.com:465` 发信。管理员回复工单时，注册邮箱有效的用户会收到提醒。邮件只提示有新回复，用户登录网站后可查看正文。配置了 `PUBLIC_BASE_URL` 时，邮件会附上客服页面链接。设置管理员收件地址后，用户提交工单或追加消息时也会发送提醒，并附上对应的后台工单链接。管理员可以在「工单管理 → 工单邮件提醒设置」中更新收件地址，留空并保存可关闭这类提醒。后台保存的地址优先于环境变量。

### Stripe 付款

安装 `requirements.txt` 里的依赖。在 Stripe 测试模式创建 Webhook，地址为站点的 `/api/stripe/webhook`，订阅 `checkout.session.completed` 和 `checkout.session.async_payment_succeeded`。将同一 Stripe 模式的 API 密钥和该端点的签名密钥写入部署目录的 `.env`，然后重启服务。

```dotenv
STRIPE_SECRET_KEY=sk_test_你的测试密钥
STRIPE_WEBHOOK_SECRET=whsec_端点签名密钥
```

付款二维码打开 Stripe 托管结账页。Stripe 确认付款后才开通套餐。测试环境应连接独立的 3x-ui 面板，避免测试付款开通正式套餐。如果订单状态为 `payment_review`，请先核对 Stripe 的收款与 3x-ui 的开通结果，再人工处理。这样可以避免在开通结果不明时重复延长套餐。

## 调试模式

### 启用调试模式
```python
# app.py - 已启用
app.run(debug=True, port=8000)
```

调试模式的优点：
- 代码更改时自动重新加载
- 更详细的错误信息
- 交互式调试器

### 禁用调试模式（生产环境）
```python
app.run(debug=False, port=8000)
```

## 日志和监控

### 查看应用日志
应用运行时，所有操作都会输出到终端：
```
* Serving Flask app 'app'
* Debug mode: on
* Running on http://127.0.0.1:8000
* Debugger is active!
```

### 查看数据库操作
启用 SQLAlchemy 日志记录（可选）：
```python
import logging
logging.basicConfig()
logging.getLogger('sqlalchemy.engine').setLevel(logging.INFO)
```

## 生产部署

### 使用 Gunicorn（推荐）
```bash
# 安装 Gunicorn
pip install gunicorn

# 运行应用
gunicorn -w 4 -b 0.0.0.0:8000 app:app
```

### 使用 Nginx 反向代理（可选）
```nginx
server {
    listen 80;
    server_name your_domain.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

### 注册优惠链接

分享 `https://malasong.date/register?promo=quarter80`。通过该链接完成注册的账号，日后购买季度、半年或年度套餐时享八折，月付按原价。可在部署目录的 `.env` 中设置 `REGISTRATION_PROMO_CODE` 来更换链接参数值，设为空可停止通过链接发放新资格。修改后重启服务。已注册账号的优惠资格保存在账号中。

### 邮箱到期提醒

填写个人邮箱的用户默认开启提醒，可在首页订阅管理中关闭。任务每小时检查一次，在到期前 3 天内为同一到期时间发送一封邮件。服务需要可用的 3x-ui 与 `GMAIL_SMTP_USERNAME`、`GMAIL_SMTP_APP_PASSWORD`。

当前线上部署目录为 `/usr/web/web3x`。部署含此功能的版本后，首次启用定时任务时执行以下命令。

```bash
sudo install -m 644 /usr/web/web3x/scripts/web3x-expiry-reminders.service /etc/systemd/system/
sudo install -m 644 /usr/web/web3x/scripts/web3x-expiry-reminders.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now web3x-expiry-reminders.timer
```

使用 `sudo systemctl list-timers web3x-expiry-reminders.timer` 查看运行计划，使用 `sudo journalctl -u web3x-expiry-reminders.service` 查看发送结果。

## 故障排除

### 问题 1: 模块导入错误
**错误信息**: ModuleNotFoundError: No module named 'flask'
**解决方案**:
```bash
pip install -r requirements.txt
```

### 问题 2: 端口被占用
**错误信息**: Address already in use
**解决方案**:
- 方法 1：改用其他端口（如 8001）
- 方法 2：关闭占用该端口的程序

### 问题 3: 数据库锁定
**错误信息**: database is locked
**解决方案**:
1. 关闭所有 Flask 实例
2. 删除 `users.db-shm` 和 `users.db-wal` 文件（如果存在）
3. 重新启动应用

### 问题 4: 购买返回 401
**症状**: 购买时显示"请先登录"错误
**解决方案**:
1. 确保已成功登录
2. 检查浏览器是否启用 Cookie
3. 清除浏览器缓存并重试

## 安全提示

1. **修改 SECRET_KEY**: 生产环境中一定要修改 `app.config['SECRET_KEY']`
2. **启用 HTTPS**: 生产环境应该使用 HTTPS 而不是 HTTP
3. **设置强密码**: 建议用户在注册时设置强密码
4. **定期备份**: 定期备份 `users.db` 数据库文件

## 参考文档

- [STATUS.md](./STATUS.md) - 系统运行状态
- [PURCHASE_FEATURE.md](./PURCHASE_FEATURE.md) - 购买功能详情
- [README.md](./README.md) - 项目概览
- [CHANGES.md](./CHANGES.md) - 最近的代码变更

## 技术支持

如遇到问题，请检查以下内容：
1. Python 版本是否为 3.7 或更高版本
2. 所有依赖是否已安装
3. 是否有足够的文件系统权限
4. 端口是否被其他程序占用
5. 数据库文件是否可访问

---

**最后更新**: 2024 年
**文档版本**: 1.0

## 支付宝沙盒

在支付宝开放平台的沙盒应用中配置 RSA2 普通公钥模式，获取沙盒应用 App ID、沙盒卖家 PID 和支付宝公钥。将应用私钥与支付宝公钥保存为两个 PEM 文件，并将私钥文件权限设为 `0600`。应用进程需要有权读取两个文件。

在服务器的 `.env` 中配置：

```dotenv
ALIPAY_MODE=sandbox
ALIPAY_APP_ID=沙盒应用AppID
ALIPAY_SELLER_ID=沙盒卖家PID
ALIPAY_PRIVATE_KEY_FILE=/绝对路径/app-private.pem
ALIPAY_PUBLIC_KEY_FILE=/绝对路径/alipay-public.pem
```

`PUBLIC_BASE_URL` 需是支付宝可访问的 HTTPS 站点。付款时会随订单提交异步通知地址 `/api/alipay/notify`。安装更新后的依赖并重启应用，购买页即显示「支付宝沙盒付款」。手机发起手机网站支付，电脑使用当面付预下单展示二维码。使用沙盒买家账号和沙盒支付宝客户端验证，沙盒测试成功时页面会显示测试结果。

正式启用前，在支付宝开放平台签约「手机网站支付」以及获准用于本站的扫码支付产品，配置正式 App ID、卖家 PID 和对应的 RSA2 密钥，再设置 `ALIPAY_MODE=live`。

## Stripe 微信扫码支付

在 Stripe 中启用微信支付，并在现有 `/api/stripe/webhook` 事件目标中加入 `payment_intent.succeeded`。保留原有 Checkout 事件以处理已发出的旧付款链接。购买页根据当前套餐金额创建微信 PaymentIntent，直接显示 Stripe 返回的订单付款码。

测试密钥生成 Stripe 模拟付款码。启用真实扫码前，需要在 Stripe 正式环境中开通微信支付、配置正式密钥及对应的 webhook 签名密钥，并验证正式 webhook 事件订阅。

在同一站点为部分用户启用 Stripe 测试模式时，正式环境继续使用 `STRIPE_SECRET_KEY` 和 `STRIPE_WEBHOOK_SECRET`。测试环境单独配置 `STRIPE_SANDBOX_SECRET_KEY` 与 `STRIPE_SANDBOX_WEBHOOK_SECRET`，并在 Stripe 测试模式注册 `/api/stripe/webhook` 端点，订阅 `payment_intent.succeeded`。管理员可在用户管理勾选「Stripe 测试」。Stripe 模拟付款成功后会为仍开启测试模式的账号开通对应套餐，关闭测试模式后，旧测试订单的回调只记录付款结果。

购买页的「支付宝付款」通过同一 Stripe 账户创建 Alipay PaymentIntent。必须在对应的 Stripe 正式或测试模式启用 Alipay，并让受限密钥拥有 Payment Intents 写入权限。支付结果仍由既有 `payment_intent.succeeded` webhook 确认。
