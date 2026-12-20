#!/usr/bin/env python3
"""Build evidence.json for q4 or q5 from the saved managed-run artifacts.

This is a drafting aid. It uses the actual answer, order status, paid amount and
retrievedContext from the saved files, then calls the same review check. The
review still does not prove a local file came from a live AWS query.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from review_evidence import load_and_check

ORDER_RE = re.compile(r'\bW\d{4,}\b', re.IGNORECASE)
STATUS_RE = re.compile(r'\b(pending|processed|delivered|shipped|cancelled|canceled|refunded|returned|completed|fulfilled)\b', re.IGNORECASE)
TRUNCATED = 'tool use was incomplete due to maximum token limits being reached.'


def read_json(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


def load_documents(paths):
    for path in paths:
        text = path.read_text(encoding='utf-8')
        if path.suffix.lower() == '.jsonl':
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
        else:
            yield read_json(path)


def iter_json_nodes(value):
    """Walk parsed JSON, including JSON text embedded in MCP text blocks."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            yield item
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, str) and item.lstrip()[:1] in ('{', '['):
            try:
                stack.append(json.loads(item))
            except (json.JSONDecodeError, TypeError):
                pass


def find_responses(paths):
    """Find AgenticRetrieve response objects that contain retrievedContext."""
    found = []
    for doc in load_documents(paths):
        for node in iter_json_nodes(doc):
            if isinstance(node, dict) and isinstance(node.get('retrievedContext'), list):
                found.append(node)
    # Prefer the response with the most non-empty retrievedContext entries and a substantive answer.
    return sorted(found, key=lambda r: (len(r.get('retrievedContext') or []), len(str(r.get('answer') or ''))), reverse=True)[0]


def iter_strings(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from iter_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from iter_strings(v)
    elif isinstance(value, str):
        yield value


def context_candidates(response):
    out = []
    seen = set()
    for item in response.get('retrievedContext') or []:
        if not isinstance(item, dict):
            continue
        identity_key = next((k for k in ('documentId', 'nodeId', 'edgeId') if item.get(k)), '')
        identity = str(item[identity_key]) if identity_key else ''
        if not identity:
            continue
        source_type = 'document' if identity_key == 'documentId' else 'entity'
        texts = []
        if isinstance(item.get('summary'), str):
            texts.append(item['summary'])
        content = item.get('content')
        if isinstance(content, dict) and isinstance(content.get('text'), str):
            texts.append(content['text'])
        elif isinstance(content, str):
            texts.append(content)
        for text in texts:
            text = text.strip()
            key = tuple(re.sub(r'\s+', '', text).lower())
            if text and key not in seen:
                seen.add(key)
                out.append({'text': text, 'source': identity, 'locator': identity, 'fallback': False,
                            'source_type': source_type})
    return out


def answer_paragraphs(answer):
    return [p.strip() for p in re.split(r'\n\s*\n', answer) if p.strip()]


def with_answer_fallback(cands, answer):
    """Last resort: use an answer paragraph itself; report it as a fallback."""
    for p in answer_paragraphs(answer):
        key = tuple(re.sub(r'\s+', '', p).lower())
        if not any(tuple(re.sub(r'\s+', '', c['text']).lower()) == key for c in cands):
            cands.append({'text': p, 'source': 'answer', 'locator': 'answer', 'fallback': True})
    return cands


def infer_order_id(answer, cands):
    counts = Counter(m.group(0).upper() for m in ORDER_RE.finditer(answer))
    if not counts:
        for c in cands:
            counts.update(m.group(0).upper() for m in ORDER_RE.finditer(c['text']))
    if not counts:
        raise ValueError('自动提取不到订单号。请用 --order-id 传入本次实际订单号。')
    return counts.most_common(1)[0][0]


def _header_index(header, *names):
    lowered = [h.strip().lower() for h in header]
    for name in names:
        if name in lowered:
            return lowered.index(name)
    return None


def table_values(cands, order_id, value_column):
    """Read the order's value from a retrievedContext table summary (tab separated)."""
    values = []
    for c in cands:
        lines = c['text'].splitlines()
        for i, line in enumerate(lines):
            header = line.split('\t')
            order_i = _header_index(header, 'order_id')
            value_i = _header_index(header, *value_column)
            if order_i is None or value_i is None:
                continue
            for row in lines[i + 1:]:
                cols = [v.strip() for v in row.split('\t')]
                if len(cols) > max(order_i, value_i) and cols[order_i] == order_id:
                    values.append((c, cols[value_i].strip()))
    return values


def infer_status(order_id, answer, cands):
    for c, value in table_values(cands, order_id, ('status',)):
        if STATUS_RE.fullmatch(value.strip()) or STATUS_RE.search(value):
            return STATUS_RE.search(value).group(1).lower()
    m = re.search(r'(?:订单(?:的)?(?:当前)?状态|当前状态|status)[^\n]{0,20}?\b(pending|processed|delivered|shipped|cancelled|canceled|refunded|returned|completed|fulfilled)\b', answer, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    # Keep policy words such as "pending" from outranking the actual order status:
    # only use contexts that mention the order id.
    counts = Counter()
    for c in cands:
        if order_id in c['text']:
            counts.update(m.group(1).lower() for m in STATUS_RE.finditer(c['text']))
    if counts:
        return counts.most_common(1)[0][0]
    raise ValueError('自动提取不到订单状态。请用 --status 传入 pending/delivered 等实际值。')


def _to_decimal(text):
    return Decimal(str(text).replace(',', '').replace('$', '').strip())


def infer_paid_amount(order_id, answer, cands):
    totals = []
    for c, value in table_values(cands, order_id, ('amount', 'paid_amount', 'total_amount')):
        try:
            totals.append((c, _to_decimal(value)))
        except InvalidOperation:
            continue
    amounts = {x[1] for x in totals}
    if len(amounts) == 1:
        return next(iter(amounts))
    m = re.search(r'(?:实付|已付|支付(?:金额)?|paid(?:\s+amount)?)[^\n\d]{0,20}\$?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', answer, re.IGNORECASE)
    if m:
        try:
            return _to_decimal(m.group(1))
        except InvalidOperation:
            pass
    if totals:
        # Multiple payment rows: sum the distinct amount values for this order.
        return sum(amounts, Decimal('0'))
    return None


def shortest_pick(cands, predicate, exclude=None):
    picks = [c for c in cands if predicate(c['text']) and (not exclude or all(c['text'] != e['text'] for e in exclude))]
    picks.sort(key=lambda c: len(c['text']))
    return picks


def citation(c):
    return {'source': c['source'], 'locator': c['locator'], 'excerpt': c['text']}


def build(run, question_id, folder, force=False, order_id=None, paid_amount=None, status=None):
    folder = folder.resolve()
    raw_path = folder / (question_id + '-raw.json')
    parent = ROOT / 'runs' / run
    if not raw_path.exists() and (parent / raw_path.name).exists():
        shutil.copy2(parent / raw_path.name, raw_path)
        print('已复制原始响应到验收目录：', raw_path)
    artifacts = [p for p in (folder / 'tools.jsonl', raw_path) if p.exists()]
    if not artifacts:
        raise FileNotFoundError('缺少 tools.jsonl 或 ' + raw_path.name + '；先完成 6.2 第 1 步。')
    others = sorted(p.name for p in folder.glob('*trace*.json'))
    response = find_responses(artifacts)
    cands = context_candidates(response)
    latest_path = folder / 'latest.json'
    latest = read_json(latest_path) if latest_path.exists() else {}
    answer = str(latest.get('answer') or response.get('answer') or '').strip()
    if not answer:
        raise ValueError('未找到可用 answer；检查 latest.json 与 q4-raw.json。')
    if TRUNCATED in answer:
        raise ValueError('latest.json 的 answer 是截断提示，不是最终答复；请先取得可用的 q4 managed 结果。')
    all_cands = with_answer_fallback(list(cands), answer)
    order_id = (order_id or '').strip().upper() or infer_order_id(answer or '', all_cands)
    status = (status or '').strip().lower() or infer_status(order_id, answer, all_cands)
    amount = _to_decimal(paid_amount) if paid_amount else infer_paid_amount(order_id, answer, all_cands)
    if amount is None and question_id == 'q4':
        raise ValueError('自动提取不到实付金额。请用 --paid-amount 传入实际值。')
    amount_text = f'{amount:.2f}' if amount is not None else ''
    eligible = status == 'pending'

    citations = []
    used = []

    def add(kind, text_candidate):
        citations.append({'kind': kind, **citation(text_candidate)})
        used.append(text_candidate)

    # policy: prefer a document passage (not a tabular query result) that contains the wording.
    def is_policy_text(text):
        lowered = text.lower()
        return 'pending' in lowered and ('cancel' in lowered or '取消' in lowered)

    policy_docs = [c for c in cands if c.get('source_type') == 'document' and is_policy_text(c['text'])]
    pol = shortest_pick(policy_docs, lambda t: True) if policy_docs else []
    if not pol:
        pol = shortest_pick(cands, is_policy_text)
    if not pol:
        pol = shortest_pick([c for c in all_cands if c['fallback']], is_policy_text)
    if not pol:
        raise ValueError('在 retrievedContext 中找不到同时含 pending 与 cancel/取消 的政策原文。')
    add('policy', pol[0])

    # transaction: prefer an orders row showing order id + current status, and a payments row with amount.
    # Prefer a table query result over prose that happens to mention the order.
    tx = shortest_pick([c for c in cands if c.get('source_type') != 'document'],
                       lambda t: order_id in t and status in t.lower())
    if not tx:
        tx = shortest_pick(cands, lambda t: order_id in t and status in t.lower())
    if not tx:
        tx = shortest_pick(all_cands, lambda t: order_id in t and status in t.lower())
    if not tx:
        raise ValueError('找不到同时含订单号与状态 ' + status + ' 的原始交易记录。')
    add('transaction', tx[0])
    # The chosen transaction excerpt may already include the payment amount (joined query result).
    if amount_text and amount_text not in tx[0]['text'].replace(',', ''):
        amount_hits = shortest_pick([c for c in cands if c['text'] != tx[0]['text']], lambda t: amount_text in t.replace(',', ''))
        if not amount_hits:
            amount_hits = shortest_pick([c for c in all_cands if c['text'] != tx[0]['text']], lambda t: amount_text in t.replace(',', ''))
        if amount_hits:
            add('transaction', amount_hits[0])

    if question_id == 'q4':
        support = shortest_pick([c for c in cands if c.get('source_type') == 'document'],
                                lambda t: order_id in t and 'ivan' in t.lower() and ('exchange' in t.lower() or '换货' in t))
        if not support:
            support = shortest_pick(cands, lambda t: order_id in t and 'ivan' in t.lower() and ('exchange' in t.lower() or '换货' in t))
        if not support:
            support = shortest_pick(all_cands, lambda t: order_id in t and 'ivan' in t.lower() and ('exchange' in t.lower() or '换货' in t))
        if not support:
            raise ValueError('找不到同时含 Ivan、换货请求和订单号的客服原文。')
        add('support_chat', support[0])

    # Put citations in the template's familiar order.
    order_kinds = {'support_chat': 0, 'transaction': 1, 'policy': 2}
    citations.sort(key=lambda x: order_kinds.get(x['kind'], 9))
    evidence = json.loads((ROOT / 'evidence-template.json').read_text(encoding='utf-8'))
    evidence['question_id'] = question_id
    evidence['answer'] = answer
    evidence['order_id'] = order_id
    evidence['paid_amount'] = amount_text
    evidence['status'] = status
    evidence['cancellation_eligible'] = eligible
    evidence['source_artifacts'] = [p.name for p in artifacts] + others
    evidence['citations'] = citations

    dest = folder / 'evidence.json'
    if dest.exists():
        old = read_json(dest)
        if str(old.get('answer', '')).strip() and not force:
            raise FileExistsError('evidence.json 已有非空 answer；用 --force 覆盖。')
    dest.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    result = load_and_check(dest)
    print('已写入：', dest)
    print('提取值：order_id=%s, paid_amount=%s, status=%s, cancellation_eligible=%s' % (order_id, amount_text or '-', status, str(eligible).lower()))
    for i, item in enumerate(citations, 1):
        print('citations[%d] kind=%s source=%s%s' % (i, item['kind'], item['source'], ' (answer fallback)' if item['source'] == 'answer' else ''))
    print('review_status:', result['review_status'])
    if result['errors']:
        print(json.dumps(result['errors'], ensure_ascii=False, indent=2))
        raise SystemExit(1)
    print('提示：自动抽取仍需人工复核 SQL、支付口径、原文上下文与最终答复。')
    return evidence


def main():
    parser = argparse.ArgumentParser(description='从已保存的 q4/q5 managed 运行记录生成 evidence.json 草稿')
    parser.add_argument('--run', default='cohort01')
    parser.add_argument('--question-id', choices=['q4', 'q5'], default='q4')
    parser.add_argument('--folder', type=Path, help='验收目录（默认 runs/<run>/<question-id>-managed）')
    parser.add_argument('--force', action='store_true', help='覆盖已有且非空的 evidence.json')
    parser.add_argument('--order-id', help='自动识别不到订单号时手动指定')
    parser.add_argument('--status', help='自动识别不到订单状态时手动指定')
    parser.add_argument('--paid-amount', help='自动识别不到实付金额时手动指定')
    args = parser.parse_args()
    folder = args.folder or ROOT / 'runs' / args.run / (args.question_id + '-managed')
    try:
        build(args.run, args.question_id, folder, force=args.force, order_id=args.order_id, status=args.status, paid_amount=args.paid_amount)
    except Exception as exc:
        print('自动生成失败：', exc, file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
