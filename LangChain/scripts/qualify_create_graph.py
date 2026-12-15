"""Run one natural-language request via the production creation graph. No flashing."""
import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardware_claw.api_config import create_model
from hardware_claw.application import create_application_coordinator
from hardware_claw.coordinator import TaskStore
from hardware_claw.create_runtime import execute_turn
from hardware_claw.projects.service import ROOT, atomic_json


async def run(request, review):
    base = ROOT / 'temp' / 'create-qualification'
    base.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(dir=base))
    store = TaskStore(directory / 'tasks')
    coordinator = create_application_coordinator(store.create(), store=store)
    atomic_json(directory / 'request.json', {'request': request, 'review': review, 'task': coordinator.task_id})
    print('record:', directory, flush=True)

    async def emit(kind, data):
        if kind in ('stage_start', 'stage_summary', 'error', 'summary'):
            with (directory / 'events.jsonl').open('a', encoding='utf8') as stream:
                stream.write(json.dumps({'kind': kind, 'data': data}, ensure_ascii=False) + '\n')
            print(kind, {k: data[k] for k in ('stage', 'status', 'api_attempts', 'elapsed_seconds',
                  'input_tokens_reported', 'output_tokens_reported', 'tokens_reported') if k in data}, flush=True)
        if kind == 'summary':
            atomic_json(directory / 'summary.json', data)

    return await execute_turn(create_model(), request, [], emit, coordinator=coordinator, with_review=review)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', required=True)
    parser.add_argument('--review', action='store_true', help='Enable the real Agent3 review and authorized simulation')
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(run(args.request, args.review)) == 'completed' else 2)
