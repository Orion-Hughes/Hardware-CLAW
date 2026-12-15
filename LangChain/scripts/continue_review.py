"""Continue a finalized evidence-limited task through its production graph suffix."""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardware_claw.api_config import create_model
from hardware_claw.application import create_application_coordinator
from hardware_claw.coordinator import TaskStore
from hardware_claw.create_runtime import execute_turn
from hardware_claw.projects.service import ProjectService


async def main(task, handoff):
    store = TaskStore()
    state = store.load(task)
    if state['active_run'] or state['latest'].get('verification') != handoff:
        raise ValueError('Task busy or review handoff changed')
    c = create_application_coordinator(task, store=store, project=ProjectService.open(state['project_id']))

    async def emit(kind, data):
        if kind == 'summary':
            print(data['final_text'], flush=True)
        elif kind in ('verification_review', 'stage_start', 'stage_summary', 'error'):
            print(kind, {k: data[k] for k in ('stage', 'path', 'status', 'tokens_reported', 'text') if k in data}, flush=True)
    return await execute_turn(create_model(), state['original_request'], [], emit, coordinator=c, evidence_from=handoff)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task')
    parser.add_argument('handoff')
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(main(args.task, args.handoff)) == 'completed' else 2)
