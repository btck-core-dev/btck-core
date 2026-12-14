# BTC-K Core

> 当前状态（2026-10-18）：MAINNET 运行中。Seed-B 已完成限速持续跟链和断线补齐验收并保持在线；钱包自动余额更新及切换已完成真实验收。PPLNS 计份、收益对账和真实付款已验收，自动付款已开启；限速公网转账入口开放。正式软件与校验文件见 [v3.2.13 Release](https://github.com/btck-core-dev/btck-core/releases/tag/v3.2.13)。

矿工请先读[SOLO/PPLNS接入地址、端口、算力及付款状态](docs/mining_pool_access.md)；中文操作见[ASIC矿机指南](docs/iceriver_mining_setup_guide.md)。SOLO为3333–3336，PPLNS为3332。自动付款状态仍以运行时安全门槛和链上确认回执为准。

BTC-K Core 包含 Python BlockDAG 节点、kHeavyHash PoW、网络隔离、持久化 UTXO、节点权威 Stratum 和本地签名钱包。正式公网状态只能由批准的 MAINNET manifest 与发布清单判定；不得把 Guardian 私网身份当作最终公网身份，也不得宣称 Monero 级隐私或已完成独立外审。交易所钱包的实际交付状态与接入契约见[交易所集成规范](docs/exchange_listing_package.md)。

## 当前安全边界

- 默认网络是 `devnet`；`testnet` 有独立 chain ID、magic、genesis 和数据目录。
- 公网 `mainnet.json` 绑定已批准的Stage-B身份及271828检查点；历史Guardian manifest只适用于原Stage-A，不能替代公网身份。
- 节点是高度、发行、奖池和 UTXO 的唯一权威；Stratum 保存独立的份额、分配和付款账本；该账本不能替代节点共识。
- CLI 在本地扫描公开 UTXO、本地签名，再向节点提交真实交易。
- 网页钱包只读；浏览器密钥生成和“随机 TXID 假广播”已关闭。
- AI 付费、DEX、桥和旧内嵌交易所适配器仍关闭。独立持久钱包已实现普通充值、真实签名提现和交易P2P中继，自 3.2.16 起在主网开放供交易所接入，各交易所按接入规范在自己的环境部署验收，详见[钱包说明](src/exchange_wallet/README.md)。
- 仓库中的历史测试密钥已视为泄露且永久仅限测试，绝不能复用于未来主网。

更详细的约束见 [网络与共识安全说明](docs/network_and_consensus_safety.md)。

## 本地 DEVNET 启动

要求 Python 3.10 或更高版本。不要使用历史 `data/chain_state.json` 作为节点状态。

```bash
export BTCK_NETWORK=devnet
export BTCK_RPC_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

python3 scripts/devnet_preflight.py
./scripts/start_node.sh --rpc-token "$BTCK_RPC_TOKEN"
```

另开终端启动节点权威 Stratum：

```bash
export BTCK_NETWORK=devnet
export BTCK_RPC_TOKEN='<与节点相同的 token>'
./scripts/start_stratum_pool.sh 3333 127.0.0.1
```

默认 RPC 只监听 `127.0.0.1:16110`。P2P 默认监听 `0.0.0.0:16111`；启动脚本显示的实际参数以节点日志为准。公网部署时不要直接暴露 RPC，使用 SSH 隧道或受控反向代理。

## CLI 钱包

```bash
# 创建钱包；拒绝覆盖已有文件，私钥不打印到终端
bin/btck-cli new --name miner -o miner_wallet.json

# 从节点取得公开 UTXO 并在本地扫描
bin/btck-cli --rpc-token "$BTCK_RPC_TOKEN" balance miner_wallet.json

# 本地签名并提交节点内存池
bin/btck-cli --rpc-token "$BTCK_RPC_TOKEN" transfer miner_wallet.json \
  --to btck1s... --amount 1.25 --fee 0.0001

# 查询 mempool/confirmed 状态
bin/btck-cli status <txid>
```

离线签名使用 `transfer --offline`，随后在联网机器使用 `broadcast <tx.json>`。签名格式现为 64 字节 BIP-340（x-only 公钥语义、tagged hash、偶数 Y 归一化），并由官方向量回归。交易所钱包的部署与验收步骤见[交易所集成规范](docs/exchange_listing_package.md)。

## Docker DEVNET

```bash
export BTCK_RPC_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up --build
```

Compose 将 RPC 仅映射到宿主机 loopback，P2P/Stratum 才对外映射；容器以非 root、只读根文件系统和移除 Linux capabilities 的方式运行。匿名服务器尚未配置时，可以先完成本机代码、测试和镜像验证，之后再部署。

## 验证

```bash
python3 -m compileall -q src sdk tools tests
python3 -m unittest discover -s tests -q
git diff --check
```

## MAINNET 发布边界

- Stage-A Guardian 不授权开放公网 P2P、矿池或钱包下载。
- 公网开放只发布 checkpoint 绑定的最新节点；不发布、不镜像、不支持 pre-genesis RC 或 P2P 1.1.x 旧节点。新加入者必须直接使用统一的 P2P 1.2.0 节点和批准后的 Stage-B manifest。
- 旧节点制品不得作为回退包；回退只能使用同一公网协议和同一 consensus fingerprint 下经过签名验证的前一正式版本。
- L2 AI 结算、DEX、wBTCK、桥和旧内嵌交易所适配保持关闭。独立钱包使用独立的 `standalone_exchange_wallet` 开关（主网自 3.2.16 起为开启），不应通过打开旧适配器来启用。
- 不得使用“从第 0 块开放挖矿的公平启动”“生产就绪”或“已完成外审”等未经事实支持的宣传。

公开 L1 已完成检查点冻结、双环境 Stage-B 核准及正式版本发布。下载目录只提供相应正式制品；不得混放历史候选版本。历史发射门槛用于说明批准过程，不表示主网仍未开放。

## 当前交付与维护清单

- [x] MAINNET Stage-B 身份、271828 检查点及双环境核准，批准号 `BTCK-STAGEB-20261012-AGY-001`；见 [MAINNET manifest](params/networks/mainnet.json)。
- [x] 节点/矿池/macOS arm64 钱包 v3.2.13 正式发布；哈希、SBOM、签名和源码见 [Release](https://github.com/btck-core-dev/btck-core/releases/tag/v3.2.13)。历史审计不覆盖随后所有修复，不能据此宣称当前完整版本经过独立外审。
- [x] Seed-B 限速原生跟链及断线补齐、Mac 真实钱包自动余额更新和多钱包切换完成验收。
- [x] PPLNS 计份、历史收益对账、真实确认付款及自动付款启用完成验收；后续定时批次仍须运行期核验。
- [x] Windows 10 x64 英文钱包已发布到同一 Release，独立源码 archive 与签名清单公开；Windows 变更保留在专用开发分支及本轮独立修复分支中，根 main 和远端 main 尚未归并。
- [ ] 发布后 RPC 偶发超时归因、持续运行和容量观察。
- [ ] 定时节点备份及完整独立恢复验收；不能把已有回退点当作每日备份已通过。
- [ ] 域名 Stratum 长连接验收；稳定直连 IP 矿机保留现有地址。
- [ ] Windows 真实有币收发、Windows 11/ARM64 及其他桌面平台分别验收；系统发布者签名另行交付。
- [ ] L2 独立候选、真实推理结算、小额彩排、财务恢复和独立审计；生产功能继续关闭。

L2 隔离开发可以与 L1 运维收尾并行。不得在生产 Seed-A 运行推理、全量扫描、压测或 Fresh IBD。具体开发与上线边界见 [L1 maintenance and L2 readiness](docs/l1_maintenance_and_l2_readiness.md)。
