"""Check evidence completeness and literal quotes against saved source artifacts.

This is a review aid, not a claim that a local file came from a live AWS query.
The reviewer still checks SQL, payment aggregation, and the actual policy wording.
"""
from __future__ import annotations
from decimal import Decimal, InvalidOperation
from pathlib import Path
import argparse
import json
import re

def strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, str):
        yield value
        # MCP tool output is often itself JSON text inside a text content block.
        try:
            nested = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return
        if isinstance(nested, (dict, list)):
            yield from strings(nested)
    elif value is not None:
        yield str(value)

def normalize(value):
    return re.sub(r'\s+', '', str(value))

def check(evidence: dict, corpus: str) -> dict:
    errors = []
    question_id = evidence.get('question_id')
    if question_id not in ['q4', 'q5']:
        errors.append('该检查器用于 q4 / q5。')
    if not evidence.get('answer'):
        errors.append('缺少待复核回答。')
    citations = evidence.get('citations', [])
    kinds = {item.get('kind') for item in citations if item.get('excerpt')}
    required = {'transaction', 'policy'} | ({'support_chat'} if question_id == 'q4' else set())
    for kind in sorted(required - kinds):
        errors.append('缺少 ' + kind + ' 原文或原始数据证据。')
    normalized_corpus = normalize(corpus)
    for index, citation in enumerate(citations, 1):
        if not citation.get('excerpt'):
            continue
        for field in ['source', 'locator', 'excerpt']:
            value = citation.get(field, '')
            if not value:
                errors.append(f'引用 {index} 缺少 {field}。')
            elif normalize(value) not in normalized_corpus:
                errors.append(f'引用 {index} 的 {field} 未在已保存来源中找到；核对原文与定位。')
    policy = '\n'.join(item.get('excerpt', '') for item in citations if item.get('kind') == 'policy')
    if 'pending' not in policy.lower() or not re.search(r'cancel|取消', policy, re.I):
        errors.append('政策原文未包含 pending 与取消条件；不能只给概括。')
    status = str(evidence.get('status', '')).strip().lower()
    if not status:
        errors.append('缺少本次查询到的订单状态。')
    decision = evidence.get('cancellation_eligible')
    if not isinstance(decision, bool) or decision != (status == 'pending'):
        errors.append('取消判断未正确应用本样例“仅 pending 可取消”的规则。')
    order_id = str(evidence.get('order_id', ''))
    transactions = '\n'.join(item.get('excerpt', '') for item in citations if item.get('kind') == 'transaction')
    if not order_id or order_id not in transactions:
        errors.append('交易证据没有对应订单号。')
    if status and status not in transactions.lower():
        errors.append('交易证据没有本次订单状态。')
    if question_id == 'q4':
        support = '\n'.join(item.get('excerpt', '') for item in citations if item.get('kind') == 'support_chat')
        if not order_id or order_id not in support:
            errors.append('客服记录没有关联到同一订单。')
        if not re.search(r'ivan', support, re.I) or not re.search(r'exchange|换货', support, re.I):
            errors.append('客服记录没有同时支持 Ivan 与换货诉求。')
        try:
            amount = Decimal(str(evidence.get('paid_amount', '')).replace(',', '').replace('$', ''))
            amount_text = f'{amount:.2f}'
            if amount_text not in transactions.replace(',', ''):
                errors.append('交易证据未体现所填实付金额；核对 payments 及聚合口径。')
        except InvalidOperation:
            errors.append('实付金额应填写可核对的美元金额。')
    return {'review_status': 'INCOMPLETE' if errors else 'READY_FOR_HUMAN_REVIEW',
            'errors': errors, 'checks': ['所需来源齐全', '引用原文可在保存来源中定位', '状态与取消规则一致'],
            'human_review': '继续复核真实查询来源、SQL、支付聚合口径、政策完整上下文与最终答复。'}

def load_and_check(path: Path) -> dict:
    evidence = json.loads(path.read_text(encoding='utf-8'))
    parts = []
    root = path.parent.resolve()
    for name in evidence.get('source_artifacts', []):
        source = (root / name).resolve()
        if not source.is_relative_to(root):
            raise ValueError('source_artifacts 只能引用当前验收目录中的来源文件。')
        body = source.read_text(encoding='utf-8')
        try:
            parts.extend(strings(json.loads(body)))
        except json.JSONDecodeError:
            # The agent's raw_mcp records live in tools.jsonl. Decode each event
            # before matching quotes, so JSON escaping does not hide excerpts.
            try:
                events = [json.loads(line) for line in body.splitlines() if line.strip()]
                for event in events:
                    parts.extend(strings(event))
            except json.JSONDecodeError:
                parts.append(body)
    result = check(evidence, '\n'.join(parts))
    if not parts:
        result['errors'].append('未提供已保存的原始响应或 Trace 文件。')
        result['review_status'] = 'INCOMPLETE'
    return result

def main():
    parser = argparse.ArgumentParser(description='Context q4/q5 证据复核辅助检查')
    parser.add_argument('evidence_file', type=Path)
    args = parser.parse_args()
    result = load_and_check(args.evidence_file.resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result['errors']:
        raise SystemExit(1)

if __name__ == '__main__':
    main()
