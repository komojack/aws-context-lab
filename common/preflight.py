"""Local checks by default; --live explicitly invokes the selected Bedrock model."""
from dataclasses import asdict
from pathlib import Path
import argparse
import importlib.metadata
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common.runtime import ModelSettings, dump

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args()
    settings = ModelSettings.from_env()
    print(dump({'python': sys.version.split()[0], 'model': asdict(settings),
                'versions': {name: importlib.metadata.version(name) for name in ['strands-harness', 'strands-agents', 'mcp-proxy-for-aws', 'mcp']}}))
    if args.live:
        import boto3
        from strands import Agent, tool
        @tool
        def probe_order(order_id: str) -> str:
            """只读连通性检查，返回固定测试订单的状态。"""
            return json.dumps({'order_id': order_id, 'status': 'pending', 'probe': True})
        agent = Agent(model=settings.strands_model(), tools=[probe_order], callback_handler=None)
        try:
            result = agent('必须调用 probe_order 查询 PROBE-001，再报告该测试订单状态。')
            calls = [block['toolUse']['name'] for message in agent.messages for block in message['content'] if 'toolUse' in block]
            if 'probe_order' not in calls:
                raise RuntimeError('模型未实际调用测试工具；不满足课前工具调用检查。')
            print(dump({'live_model_probe': str(result), 'tool_calls': calls,
                        'usage': result.metrics.accumulated_usage}))
        finally:
            agent.shutdown()
    else:
        print('Local checks complete; no model call was made. Run with --live for the live model test.')

if __name__ == '__main__':
    main()
