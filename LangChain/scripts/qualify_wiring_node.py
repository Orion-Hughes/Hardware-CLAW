"""Run a single real wiring node in root temp; never compile, simulate or flash."""
import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hardware_claw import limits
from hardware_claw.api_config import create_model
from hardware_claw.coordinator import Coordinator, TaskStore
from hardware_claw.projects.service import ProjectService, ROOT, atomic_json
from hardware_claw.stages.generation import GenerationTrace
from hardware_claw.stages.generation_wiring import run_wiring


async def main(args):
    base = ROOT/'temp'/'wiring-qualification'
    base.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(dir=base))
    project = ProjectService.create('wiring qualification', args.request, 'vscode', workspace=directory/'projects')
    store = TaskStore(directory/'tasks')
    c = Coordinator(store.create(project.id), store=store, project=project)
    c.begin_turn(args.request)
    trace = GenerationTrace(c, args.hardware)
    result = {}
    try:
        async with asyncio.timeout(limits.GENERATION_TIMEOUT_SECONDS):
            h = await run_wiring(create_model(max_tokens=limits.GENERATION_OUTPUT_TOKENS), trace,
                                 {'original_request': args.request}, project.get()['version'])
        result = {'status': 'handoff_ready', 'project_version': h['version'], 'gpio_rows': h['gpio_map']['rows']}
    except Exception as exc:
        result = {'status': 'failed', 'error': getattr(exc, 'code', type(exc).__name__)}
        raise
    finally:
        result['metrics'] = trace.metrics()
        atomic_json(directory/'record.json', {**result, 'events': trace.events})
        print(json.dumps({**result, 'record': str(directory/'record.json')}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--request', required=True)
    parser.add_argument('--hardware', required=True, nargs='+')
    asyncio.run(main(parser.parse_args()))
