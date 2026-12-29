# 从客户端验证工作台 HTTPS

请在用户实际使用的网络中打开登记的站点地址，验证工作台、管理页和同源 API 都能通过该地址访问。
先确认客户端信任站点证书，再检查工作台账号有没有相应权限。有关部署角色和防火墙规则，请参阅[网关运维](README.md)。

证书和同源请求验证通过后，再登录普通成员账号执行[第一项任务](../../docs/getting_started.md#发出第一条消息)。若能打开页面却没有可选角色，转查[账号与智能体授权](../../docs/governance/identity_scope_material_flow.md)，保留本页的传输层核验结果。

## 地址和证书

- 向运维人员索取完整站点地址和公开根证书，并通过独立渠道获取 SHA-256 指纹。浏览器无需接收私钥、数据库凭据或模型凭据。
- 对于自有根 CA，先核对指纹，再按组织的终端策略配置浏览器信任。对 DER 格式的证书，可执行
  `openssl x509 -inform DER -in "$ROOT_CA_DER" -out "$ROOT_CA_PEM"`。
- 证书的 SAN 必须覆盖实际访问地址。IP 地址需要对应的 IP SAN，域名需要对应的 DNS SAN。
  容器网关启用了来源限制时，按网关实际看到的 IPv4 逐个登记 `/32`，包括经过地址转换后的调用来源。
- 切换根证书时，确认所有获准客户端都已取得新信任材料，再按[轮换手册](../../docs/governance/credential_rotation.md)切换。

## 分层验证

以下命令中的 `SITE` 是实际 HTTPS 地址，包含端口，末尾不带斜杠。`HOST` 和 `PORT` 分别表示主机和端口。
从获准客户端执行。不要跳过证书或主机名校验。

```sh
nc -vz -w 5 "$HOST" "$PORT"
openssl x509 -in "$ROOT_CA_PEM" -noout -subject -issuer -dates -fingerprint -sha256
curl --cacert "$ROOT_CA_PEM" --connect-timeout 5 --max-time 15 --fail --output /dev/null --write-out '%{http_code}\n' "$SITE/"
curl --cacert "$ROOT_CA_PEM" --connect-timeout 5 --max-time 15 --output /dev/null --write-out '%{http_code}\n' \
  "$SITE/business-workbench-api/v1/account/session"
```

Windows 客户端也可用 `Test-NetConnection -ComputerName $SiteHost -Port $SitePort` 检查 TCP 连通性。
首页应返回 200。未携带登录会话时，账号会话接口应返回 401。错误的 CA 或证书名称必须让握手失败。
`/healthz` 与 `/readyz` 仅用于服务本机探针，不向用户端转发。

## 浏览器验收与排障

打开首页，登录后检查角色和组织，刷新工作区深链，发送消息并验证流式更新。退出后确认原会话失效。
账号和工具权限验证见[工作台验收](../OPERATIONS.md#工作台验收)。

TCP 超时先核对监听、来源、路由和 ACL。证书失败检查时钟、信任链、到期时间与 SAN。
若小型请求成功但浏览器卡在握手，核对实际客户端路径上的 MTU 和 MSS。容器内部探针不会覆盖宿主的端口映射路径。
遇到 403 时分别检查来源限制、站点地址、同源写请求保护及当前账号权限。按请求追踪号查询服务端日志，不收集用户的会话值。
