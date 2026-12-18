# AWS Context 订单与政策联合查询项目

项目仓库：https://github.com/komojack/aws-context-lab.git

本项目由同实验的 CloudFormation 模板预置到 `/workshop/aws-context-lab`。先按操作手册在控制台 Quick create 创建官方样例，再设置真实 Agent Context ID。

```bash
source ./env.sh
source .venv/bin/activate
python common/preflight.py
python common/preflight.py --live
python context_lab.py --help
export AGENT_CONTEXT_ID=替换为控制台中的真实ID
python context_lab.py doctor --run cohort01
python context_lab.py discover --run cohort01
```

`preflight --live` 调用 Bedrock；`doctor` 只检查本地配置和代理。`discover` 通过实例临时身份签名连接 AWS 托管 MCP 服务，读取完整工具分页。endpoint 与签名区域以控制台 Integration 页为准。

- `questions.json`：订单、文档与联合查询题面，不包含 Ivan 的答案。
- `context_lab.py`：远程发现、查询、托管 / 低层 Kimi 路径、真实选单与导出。
- `mcp_access.py`：签名代理、完整分页、工具名称兼容和 schema 参数装配。
- `review_evidence.py`：三类证据、原文匹配和取消条件的辅助检查。
- `evidence-template.json`：实际证据填报模板；来源文件与引用必须来自本次查询。

managed 与 lowlevel 使用同一 Kimi、Agent Context 和原始资料。每题独立会话，pending 选单记录与正式复测题面分开；实际订单状态和政策仍须重新查询。辅助检查通过后继续人工复核 SQL、支付口径和原文上下文。
