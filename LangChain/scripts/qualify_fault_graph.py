"""Blind fault qualification on a private copy of a completed creation and task store.

Never an application mode. Only the test runner sees old/new text. Production graph
nodes perform the read-only diagnosis, dispatch, repair, rebuild and re-review.
"""
import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from langgraph.graph import START
from hardware_claw import limits
from hardware_claw.api_config import create_model
from hardware_claw.application import create_application_coordinator
from hardware_claw.coordinator import TaskStore
from hardware_claw.coordinator.create_graph import _creation_nodes
from hardware_claw.projects.service import ProjectService, ROOT, atomic_json
from hardware_claw.stages.generation import attach_generation
from hardware_claw.stages.generation_finish import inspect_candidate
from hardware_claw.stages.project_review_records import check_runtime_evidence
from hardware_claw.stages.verification import attach_verification


async def qualify(run_id, path, old, new):
    base = (ROOT / 'temp/create-qualification').resolve()
    source = (base / run_id).resolve()
    if source.parent != base or not source.is_dir() or old == new:
        raise ValueError('Expected an existing qualification run and a real change')
    read = lambda name: json.loads((source / name).read_text('utf8'))
    summary, original = read('summary.json'), read('request.json')
    if summary['status'] != 'completed' or summary['project']['build'] != 'pass':
        raise ValueError('Use a completed, compiled project')
    directory = Path(tempfile.mkdtemp(prefix='fault-', dir=base))
    print('record:', directory, flush=True)
    saved = ProjectService.open(summary['project']['project_id'])
    private = ProjectService(directory / saved.id)
    with saved.locked():
        if saved.get()['version'] != summary['project']['version']:
            raise ValueError('Original revision has moved since qualification')
        shutil.copytree(saved.root, private.root, ignore=lambda folder, names:
                        ['access.lock'] if Path(folder) == saved.meta else [])
    origin_db, store = TaskStore(source / 'tasks'), TaskStore(directory / 'tasks')
    with origin_db.connect() as src, store.connect() as dst:
        src.backup(dst)
    c = create_application_coordinator(original['task'], store=store, project=private)
    start = time.monotonic()
    record = {'source_run': run_id, 'original': str(saved.root), 'copy': str(private.root),
              'mutation': {'path': path, 'old': old, 'new': new}, 'nodes': [], 'children': []}
    async def emit(kind, data):
        if kind == 'stage_summary':
            record['children'].append(data)
            print(kind, {k: data[k] for k in ('status', 'api_attempts', 'tokens_reported')}, flush=True)
    try:
        c.begin_turn(original['request'])
        private.patch_file(saved.get()['version'], path, old, new)
        revision = private.get()['version']
        record['fault_version'] = revision
        checked = await inspect_candidate(private, revision)
        if checked['step'] != 'build' or checked['report']['verdict'] != 'pass':
            raise ValueError('Mutation must build and reach behavioral review')
        private.export(revision)
        model = create_model()
        attach_generation(c, model, emit)
        attach_verification(c, model, emit)
        graph = _creation_nodes(c, with_review=True)
        graph.add_edge(START, 'review')
        reviews = record['reviews'] = []
        async with asyncio.timeout(limits.COORDINATOR_STAGE_TIMEOUT_SECONDS):
            async for event in graph.compile().astream({'revision': revision}, stream_mode='updates',
                    config={'recursion_limit': limits.COORDINATOR_GRAPH_STEPS}):
                for name, delta in event.items():
                    record['nodes'].append({'node': name, **delta})
                    print(name, delta.get('status'), delta.get('revision'), delta.get('functional'), flush=True)
                    if name == 'review' and delta['status'] == 'completed':
                        result = store.record(c.task_id, delta['handoff'])['result']
                        ref = result['review_report_ref']
                        report = store.record(c.task_id, ref)
                        if report != json.loads((private.meta / 'reviews' / ref / 'review.json').read_text('utf8')):
                            raise ValueError('Review does not match task store')
                        # Evidence reads are version-bound: check before resuming the graph
                        # and allowing Agent2 to advance the working copy.
                        check_runtime_evidence(private, report)
                        reviews.append({'ref': ref, 'version': report['project_version'],
                            'observed': report['execution_performed'], 'repairs': len(report['repair_requests']),
                            'runtime_citations': sum(e['kind'] == 'runtime' for i in report['items'] for e in i['evidence'])})
        ns = record['nodes']
        record['closed'] = ([n['node'] for n in ns] == ['review', 'repair', 'review', 'deliver']
            and ns[0].get('functional') == 'fail' and ns[1]['revision'] > revision
            and ns[2]['revision'] == ns[1]['revision'] and ns[2].get('functional') == 'pass'
            and ns[3].get('delivery_scope') == 'verified' and len(reviews) == 2
            and reviews[0]['repairs'] and all(r['observed'] and r['runtime_citations'] for r in reviews)
            and saved.get()['version'] == summary['project']['version'])
        return record['closed']
    finally:
        children = record['children']
        record['elapsed_seconds'] = round(time.monotonic() - start, 2)
        record['usage_complete'] = all(s['usage_complete'] for s in children)
        for key in ('api_attempts', 'input_tokens_reported', 'output_tokens_reported', 'tokens_reported'):
            record[key] = sum(s[key] for s in children) if all(s.get(key) is not None for s in children) else None
        atomic_json(directory / 'summary.json', record)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for opt in ('run', 'path', 'old', 'new'):
        p.add_argument('--' + opt, required=True)
    a = p.parse_args()
    sys.exit(0 if asyncio.run(qualify(a.run, a.path, a.old, a.new)) else 2)
